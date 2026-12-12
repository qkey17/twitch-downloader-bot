"""Run an administrative local phase with the application's ResourceSlot."""

import argparse
import asyncio
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import logging
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

RUNTIME = Path('/usr/local/libexec/tdb-resource-slot')
POLICY = Path('/etc/tdb-resource-slot.conf')
SNAPSHOT_WAIT = 120
OFFLINE_WAIT = 300
DEPLOY_WAIT = 120


class AdminSlotError(OSError):
    pass


class WorkerUncertain(AdminSlotError):
    """An administrative child group could not be confirmed empty."""


def trusted(path):
    for item in (path, *path.parents):
        info = item.lstat()
        predicate = stat.S_ISREG if item == path else stat.S_ISDIR
        if (not predicate(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or item == path and info.st_nlink != 1):
            raise AdminSlotError('untrusted_resource_slot_installation')
    return path


def load(path, name):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def operational_gate(tool):
    """Only source checkouts use a local adapter. Installed tools require the bundle."""
    tool = Path(tool).resolve()
    if tool.parent == RUNTIME:
        return configured_gate(installed=True)
    if os.name != 'posix' or (
        not POLICY.exists() and not POLICY.is_symlink()
        and (tool.parent.parent / 'src' / 'resource_slot.py').is_file()
        and tool.parent.name == 'tools'
        and tool.parent.parent.joinpath('deploy', 'oracle_deploy.sh').is_file()
        and not str(tool).startswith('/home/ubuntu/tdb-admin/')
    ):
        return configured_gate(installed=False)
    return load(trusted(RUNTIME / 'resource_slot_admin.py'), 'tdb_installed_slot').configured_gate(installed=True)


def configured_gate(*, installed):
    if installed:
        try:
            with trusted(POLICY).open('rb') as stream:
                policy = stream.read(128)
        except OSError:
            raise AdminSlotError('resource_slot_policy_unavailable') from None
        if policy not in (b'TCD_RESOURCE_SLOT=off\n', b'TCD_RESOURCE_SLOT=required\n'):
            raise AdminSlotError('invalid_resource_slot_policy')
        mode = policy.decode('ascii').strip().split('=')[1]
        if os.getenv('TCD_RESOURCE_SLOT', mode) != mode:
            raise AdminSlotError('inconsistent_resource_slot_policy')
        library = RUNTIME / 'resource_slot.py'
    else:
        mode = os.getenv('TCD_RESOURCE_SLOT', 'off')
        library = Path(__file__).resolve().parents[1] / 'src' / 'resource_slot.py'
    if mode == 'off':
        return LocalGate()
    if mode != 'required':
        raise AdminSlotError('invalid_resource_slot_policy')
    try:
        module = load(trusted(library) if installed else library, 'tdb_admin_resource_slot')
    except OSError:
        raise AdminSlotError('resource_slot_library_unavailable') from None
    return LocalGate(module.ResourceSlot(), unavailable=module.SlotUnavailable)


class LocalGate:
    def __init__(self, slot=None, *, unavailable=()):
        self.slot = slot
        self.unavailable = unavailable
        self.active = False
        self.fd = None

    def assert_idle(self):
        if self.active:
            raise AdminSlotError('operation_requires_released_resource_slot')

    def run(self, phase, operation, *, wait=OFFLINE_WAIT, check=None):
        self.assert_idle()
        if check is not None:
            check()

        def run_with_fd(fd):
            self.active, self.fd = True, fd
            try:
                return operation()
            finally:
                self.active, self.fd = False, None

        async def run_protected():
            async with self.slot.hold(phase, timeout=wait, check=check) as fd:
                return run_with_fd(fd)

        if self.slot is None:
            return run_with_fd(None)
        try:
            return asyncio.run(run_protected())
        except self.unavailable as exc:
            raise AdminSlotError(str(exc)) from None


@contextmanager
def cancellation():
    received = []
    previous = {}

    def interrupt(signum, _frame):
        received.append(signum)

    def check():
        if received:
            raise AdminSlotError('operation_interrupted')

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, 'SIGHUP', None)):
        if sig is not None:
            previous[sig] = signal.signal(sig, interrupt)
    try:
        yield check
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def command(gate, argv, seconds, check, lease_fds=()):
    # The signal handler records cancellation, including between fork and Popen
    # returning. Once spawned, cancellation owns termination and reap.
    fd = gate.fd
    options = {}
    if os.name == 'posix':
        options = dict(start_new_session=True, pass_fds=(*lease_fds, *((fd,) if fd is not None else ())))
    process = subprocess.Popen(argv, **options)
    deadline = time.monotonic() + seconds
    try:
        while True:
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdminSlotError('command_deadline')
            try:
                return process.wait(timeout=min(.2, remaining))
            except subprocess.TimeoutExpired:
                continue
    finally:
        _retire(process)


def _retire(process):
    if os.name != 'posix':
        if process.poll() is None:
            process.kill()
        process.wait()
        return

    def signal_group(sig):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return False
        return True

    process.poll()
    if not signal_group(signal.SIGTERM):
        process.wait()
        return
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    if signal_group(signal.SIGKILL):
        process.wait()
        deadline = time.monotonic() + 2
        while signal_group(0):
            if time.monotonic() >= deadline:
                raise WorkerUncertain('worker_group_not_confirmed_empty')
            time.sleep(.05)
    process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lease-fd', type=int, action='append', default=[])
    parser.add_argument('--wait', type=int, choices=(DEPLOY_WAIT, OFFLINE_WAIT), default=DEPLOY_WAIT)
    parser.add_argument('phase', choices=('deploy-check', 'deploy-update', 'deploy-imports'))
    parser.add_argument('seconds', type=int, choices=(60,))
    parser.add_argument('argv', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.argv:
        parser.error('a local executable is required')
    if os.name == 'posix' and os.geteuid() == 0:
        parser.error('administrative local phases require the service account')
    logging.basicConfig(level=logging.INFO)
    try:
        gate = operational_gate(__file__)
        with cancellation() as check:
            return gate.run(args.phase, lambda: command(gate, args.argv, args.seconds, check, args.lease_fd),
                            wait=args.wait, check=check)
    except WorkerUncertain:
        parser.exit(125, 'ERROR: local worker retirement could not be confirmed\n')
    except (AdminSlotError, OSError):
        parser.exit(1, 'ERROR: local resource phase failed or was not admitted\n')


if __name__ == '__main__':
    sys.exit(main())
