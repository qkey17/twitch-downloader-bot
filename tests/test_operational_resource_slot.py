"""Exercise the installed-tool adapter without Oracle, systemd or cloud access."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from src import resource_slot
from tools import offsite_backup, resource_slot_admin as admin


class PolicyTests(unittest.TestCase):
    def test_missing_and_contradictory_installed_policy_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / 'mode'
            with patch.object(admin, 'POLICY', policy), patch.object(admin, 'trusted', lambda path: path):
                with self.assertRaises(admin.AdminSlotError):
                    admin.configured_gate(installed=True)
                policy.write_bytes(b'TCD_RESOURCE_SLOT=required\n')
                with patch.dict(os.environ, {'TCD_RESOURCE_SLOT': 'off'}):
                    with self.assertRaises(admin.AdminSlotError):
                        admin.configured_gate(installed=True)
                policy.write_bytes(b'TCD_RESOURCE_SLOT=off\n')
                with patch.dict(os.environ, {'TCD_RESOURCE_SLOT': 'off'}):
                    gate = admin.configured_gate(installed=True)
                self.assertEqual('ok', gate.run('verify', lambda: 'ok'))
                self.assertIsNone(gate.fd)

    def test_no_network_or_nested_phase_while_admitted(self):
        gate = admin.LocalGate()
        external = offsite_backup.External(Path.cwd(), offsite_backup.Limits(local_reserve=1))
        external.resource_gate = gate
        with patch.object(offsite_backup.subprocess, 'Popen') as spawn:
            with self.assertRaises(offsite_backup.OffsiteError):
                gate.run('pack', lambda: external.rc('check'))
            spawn.assert_not_called()
        with self.assertRaises(admin.AdminSlotError):
            gate.run('verify', lambda: gate.run('restore', lambda: None))
        gate.assert_idle()


ORPHAN = """
import os, sys, time
from pathlib import Path
from src import resource_slot
from tools import resource_slot_admin as admin
slot = resource_slot.ResourceSlot(sys.argv[1], group=os.getgid(), uid=os.getuid(), cooldown=0)
gate = admin.LocalGate(slot, unavailable=resource_slot.SlotUnavailable)
worker = '''
import os, sys, time
from pathlib import Path
assert os.fstat(int(sys.argv[3])).st_ino == Path(sys.argv[4]).stat().st_ino
Path(sys.argv[1]).write_text(str(os.getpid()))
until = time.monotonic() + 12
while not Path(sys.argv[2]).exists() and time.monotonic() < until:
    time.sleep(.02)
'''
gate.run('test-orphan', lambda: admin.command(gate,
    [sys.executable, '-c', worker, sys.argv[2], sys.argv[3], str(gate.fd), sys.argv[1]], 12, lambda: None))
"""


@unittest.skipUnless(sys.platform == 'linux', 'real Linux flock required')
class LinuxOwnershipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        lock_dir = self.root / 'slot'
        lock_dir.mkdir(mode=0o750)
        self.path = lock_dir / 'resource.lock'
        self.path.touch(mode=0o660)
        self.path.chmod(0o660)
        lock_dir.chmod(0o750)

    def gate(self):
        slot = resource_slot.ResourceSlot(self.path, group=os.getgid(), uid=os.getuid(), cooldown=0)
        return admin.LocalGate(slot, unavailable=resource_slot.SlotUnavailable)

    def wait_until(self, check):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(.025)
        self.fail('worker did not reach the expected boundary')

    def test_required_missing_and_contended_slot_do_not_enter_protected_work(self):
        work = Mock()
        gate = self.gate()
        gate.run('snapshot', lambda: self._contended(work), wait=1)
        self.path.unlink()
        with self.assertRaises(admin.AdminSlotError):
            gate.run('snapshot', work, wait=.1)
        work.assert_not_called()

    def _contended(self, work):
        # A separate open file description competes even inside this process.
        import fcntl
        with self.path.open('r+b') as separate:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(separate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        work.assert_not_called()

    def test_worker_keeps_open_description_after_supervisor_sigkill(self):
        ready, release = self.root / 'worker', self.root / 'release'
        root = Path(__file__).resolve().parents[1]
        worker = subprocess.Popen([sys.executable, '-c', ORPHAN, self.path, ready, release], cwd=root)
        try:
            self.wait_until(lambda: ready.exists() and ready.stat().st_size)
            worker.kill()
            self.assertEqual(-signal.SIGKILL, worker.wait(timeout=3))
            with self.assertRaises(admin.AdminSlotError):
                self.gate().run('resume-while-child-lives', self.fail, wait=.1)
            release.touch()
            self.assertEqual('idle', self.gate().run('after-child-exit', lambda: 'idle', wait=3))
        finally:
            release.touch(exist_ok=True)
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=3)

    def test_signal_during_spawn_retires_the_worker_before_release(self):
        gate = self.gate()
        real_popen = subprocess.Popen
        processes = []

        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
            return process

        with admin.cancellation() as check, patch.object(admin.subprocess, 'Popen', spawn):
            with self.assertRaisesRegex(admin.AdminSlotError, 'operation_interrupted'):
                gate.run('compile', lambda: admin.command(
                    gate, [sys.executable, '-c', 'import time; time.sleep(10)'], 12, check), check=check)
        self.assertIsNotNone(processes[0].poll())
        self.assertEqual('idle', self.gate().run('before-start', lambda: 'idle', wait=1))
