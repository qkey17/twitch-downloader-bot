"""Exercise the v2 contract with independent Linux open file descriptions."""

import asyncio
import errno
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

from src import resource_slot


PEER = """
import fcntl, sys
def probe():
    with open(sys.argv[1], 'r+b') as demand:
        try: fcntl.flock(demand, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return False
    return True
if not probe():
    print('demand', flush=True)
    sys.exit(0)
print('checked', flush=True)
input()
with open(sys.argv[2], 'r+b') as resource:
    try: fcntl.flock(resource, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('resource_busy', flush=True)
        sys.exit(0)
    print('locked', flush=True)
    input()
    if not probe():
        print('yield', flush=True)
        sys.exit(0)
    print('admitted', flush=True)
    input()
print('finished', flush=True)
"""

TCD = """
import asyncio, os, sys
from src.resource_slot import ResourceSlot
async def hold():
    slot = ResourceSlot(sys.argv[1], uid=os.getuid(), group=os.getgid(), protocol='v2')
    checks = 0
    def check():
        nonlocal checks
        checks += 1
        if checks == 2:  # Main is held by the test, so the second turn follows publication.
            print('pending', flush=True)
    async with slot.hold('independent', timeout=5, check=check):
        await asyncio.sleep(5)
asyncio.run(hold())
"""


@unittest.skipUnless(sys.platform == 'linux', 'requires Linux flock and procfs')
class PriorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'locks'
        root.mkdir()
        root.chmod(0o750)
        self.main = root / 'resource.lock'
        self.demand = root / 'tcd-demand.lock'
        for p in (self.main, self.demand):
            p.touch()
            p.chmod(0o660)
        self.slot = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid(), protocol='v2')

    async def process(self, code, *paths):
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', code, *map(str, paths),
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.retire, child)
        return child

    async def retire(self, child):
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(child.wait(), 3)

    async def response(self, child, expected):
        self.assertEqual(expected.encode() + b'\n', await asyncio.wait_for(child.stdout.readline(), 3))

    async def advance(self, child, expected):
        child.stdin.write(b'\n')
        await child.stdin.drain()
        await self.response(child, expected)

    async def peer(self):
        return await self.process(PEER, self.demand, self.main)

    def probe(self, path, *, shared=False):
        import fcntl
        with path.open('r+b') as handle:
            try:
                fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    async def pending(self):
        for _ in range(100):
            if not self.probe(self.demand):
                return
            await asyncio.sleep(.01)
        self.fail('TCD did not publish demand')

    async def test_peer_yields_when_tcd_publishes_before_first_check(self):
        async with self.slot.hold('active'):
            await self.response(await self.peer(), 'demand')
        child = await self.peer()
        await self.response(child, 'checked')
        await self.advance(child, 'locked')
        await self.advance(child, 'admitted')
        await self.advance(child, 'finished')

    async def test_demand_between_peer_checks_overrides_its_first_probe(self):
        import fcntl
        child = await self.peer()
        await self.response(child, 'checked')
        with self.demand.open('r+b') as request:
            fcntl.flock(request, fcntl.LOCK_SH | fcntl.LOCK_NB)
            await self.advance(child, 'locked')
            await self.advance(child, 'yield')
            self.assertEqual(0, await asyncio.wait_for(child.wait(), 3))
            async with self.slot.hold('tcd'):
                self.assertFalse(self.probe(self.main))

    async def test_peer_rechecks_after_resource_lock_and_keeps_admitted_emote(self):
        for already_admitted in (False, True):
            with self.subTest(already_admitted=already_admitted):
                child = await self.peer()
                await self.response(child, 'checked')
                await self.advance(child, 'locked')
                if already_admitted:
                    await self.advance(child, 'admitted')
                entered, release = asyncio.Event(), asyncio.Event()

                async def operation():
                    async with self.slot.hold('tcd', timeout=3):
                        entered.set()
                        await release.wait()

                task = asyncio.create_task(operation())
                try:
                    await self.pending()
                    self.assertFalse(entered.is_set())
                    await self.advance(child, 'finished' if already_admitted else 'yield')
                    await asyncio.wait_for(entered.wait(), 2)
                    await self.response(await self.peer(), 'demand')
                finally:
                    release.set()
                    await asyncio.wait_for(task, 4)
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))

    async def test_exclusive_probe_delays_demand_without_taking_resource_and_respects_deadline(self):
        import fcntl
        with self.demand.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
                async with self.slot.hold('blocked-demand', timeout=.08):
                    self.fail('unexpected admission')
            self.assertTrue(self.probe(self.main))
        self.assertTrue(self.probe(self.demand))

    async def test_independent_processes_and_local_waiters_release_only_their_own_demand(self):
        import fcntl
        with self.main.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            actors = [await self.process(TCD, self.main) for _ in range(2)]
            for actor in actors:
                await self.response(actor, 'pending')
            actors[0].send_signal(signal.SIGKILL)
            self.assertEqual(-signal.SIGKILL, await asyncio.wait_for(actors[0].wait(), 3))
            self.assertFalse(self.probe(self.demand))
            tasks = [asyncio.create_task(self.wait_for_local()) for _ in range(2)]
            await asyncio.sleep(0)
            self.assertEqual(2, len(self.slot.waiters))
            actors[1].send_signal(signal.SIGKILL)
            self.assertEqual(-signal.SIGKILL, await asyncio.wait_for(actors[1].wait(), 3))
            self.assertFalse(self.probe(self.demand))
            for index, task in enumerate(tasks):
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(index == 1, self.probe(self.demand))
        self.assertTrue(self.probe(self.main))

    async def wait_for_local(self):
        async with self.slot.hold('queued', timeout=4):
            self.fail('unexpected local admission')

    async def test_maintenance_and_shutdown_release_waiting_demand(self):
        import fcntl
        paused = False
        self.slot.admit = lambda: not paused
        with self.main.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for shutdown in (False, True):
                task = asyncio.create_task(self.wait_for_local())
                await self.pending()
                if shutdown:
                    self.slot.close_admission()
                else:
                    paused = True
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'admission_closed'):
                    await asyncio.wait_for(task, 1)
                self.assertTrue(self.probe(self.demand))
                paused = False

    async def test_missing_bad_permissions_and_replaced_inodes_refuse_both_files(self):
        for path in (self.main, self.demand):
            with self.subTest(path=path.name):
                async with self.slot.hold('establish'):
                    pass
                held = path.with_name('parked')
                path.rename(held)
                with self.assertRaises(resource_slot.SlotUnavailable):
                    async with self.slot.hold('missing'):
                        self.fail('admitted missing file')
                path.touch()
                path.chmod(0o600)
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'invalid_inode'):
                    async with self.slot.hold('bad-mode'):
                        self.fail('admitted wrong mode')
                path.chmod(0o660)
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'replaced_inode'):
                    async with self.slot.hold('replaced'):
                        self.fail('admitted replaced file')
                path.unlink()
                held.rename(path)
                self.assertTrue(self.probe(self.main))
                self.assertTrue(self.probe(self.demand))

    async def test_free_v2_phases_never_start_a_retry_or_cooldown(self):
        for phase in ('source_probe_and_scan', 'mp4_mux', 'snapshot-verify', 'deploy-check'):
            with patch.object(resource_slot.random, 'uniform', side_effect=AssertionError('unexpected wait')):
                async with self.slot.hold(phase, timeout=.1):
                    self.assertFalse(self.probe(self.demand))
            self.assertTrue(self.probe(self.demand))
            self.assertTrue(self.probe(self.main))

    async def test_flock_error_on_each_file_refuses_before_work(self):
        import fcntl
        flock = fcntl.flock
        for path in (self.main, self.demand):
            with self.subTest(path=path.name):
                inode = path.stat().st_ino

                def fail_target(fd, flags):
                    if os.fstat(fd).st_ino == inode:
                        raise OSError(errno.EIO, 'fixture')
                    return flock(fd, flags)

                with patch.object(fcntl, 'flock', fail_target):
                    with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'invalid_or_unavailable_lock'):
                        async with self.slot.hold('broken-flock'):
                            self.fail('admitted after a flock error')
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))

    async def test_intermediate_policy_publishes_demand_and_keeps_the_second(self):
        slot = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid(),
                                         protocol='v2-demand', cooldown=0)
        async with slot.hold('first'):
            self.assertFalse(self.probe(self.demand))
        self.assertTrue(self.probe(self.demand))
        with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
            async with slot.hold('second', timeout=.1):
                self.fail('intermediate policy dropped the cooldown')
        self.assertTrue(self.probe(self.demand))

    async def test_local_fifo_handoff_wakes_without_waiting_for_the_retry_interval(self):
        order = []

        async def queued(number):
            async with self.slot.hold('queued', timeout=1):
                order.append(number)

        with patch.object(resource_slot.random, 'uniform', return_value=10):
            async with self.slot.hold('active'):
                tasks = [asyncio.create_task(queued(number)) for number in (1, 2)]
                await asyncio.sleep(0)
                self.assertEqual(3, len(self.slot.waiters))
            await asyncio.wait_for(asyncio.gather(*tasks), .5)
        self.assertEqual([1, 2], order)
        self.assertTrue(self.probe(self.demand))
