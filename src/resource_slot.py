"""Cross-application ownership of the Linux resource and TCD demand locks."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
import errno
import logging
import math
import os
from pathlib import Path
import random
import shutil
import stat
import sys

PATH = Path('/run/tcd-7tg/resource.lock')
POLICY = Path('/etc/tdb-resource-slot.conf')
PROTOCOLS = ('v1', 'v2-demand', 'v2')
WAIT = 120
NOTICE = 60
POLL = (.2, .5)
log = logging.getLogger(__name__)


class SlotUnavailable(TimeoutError):
    """A protected operation was never admitted."""


def _identity(info):
    return info.st_dev, info.st_ino


def _check(info, predicate, uid, gid, mode):
    if (not predicate(info.st_mode) or info.st_uid != uid or info.st_gid != gid
            or stat.S_IMODE(info.st_mode) != mode):
        raise SlotUnavailable('invalid_inode')


def _no_acl(fd):
    try:
        os.getxattr(fd, 'system.posix_acl_access')
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.ENOTSUP):
            return
        raise
    raise SlotUnavailable('unexpected_acl')


def _policy_stamp(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1:
        raise ValueError('untrusted_resource_slot_policy')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_policy(path, environment, *, inherited=False):
    """Read the trusted policy and pin its generation for this consumer."""
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022:
        raise ValueError('untrusted_resource_slot_policy_directory')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        stamp = _policy_stamp(os.fstat(stream.fileno()))
        data = stream.read(128)

    def still_current():
        try:
            if _policy_stamp(path.lstat()) == stamp:
                return True
        except (ValueError, OSError):
            pass
        raise SlotUnavailable('resource_slot_policy_changed')

    still_current()
    return (*parse_policy(data, environment, inherited=inherited), still_current)


def parse_policy(data, environment, *, inherited=False):
    first, newline, rest = data.partition(b'\n')
    mode = {b'TCD_RESOURCE_SLOT=off': 'off', b'TCD_RESOURCE_SLOT=required': 'required'}.get(first)
    protocols = {f'TCD_RESOURCE_SLOT_PROTOCOL={protocol}\n'.encode(): protocol for protocol in PROTOCOLS}
    protocol = protocols.get(rest) if rest else 'v1'
    if not newline or mode is None or protocol is None or (mode == 'off' and protocol != 'v1'):
        raise ValueError('invalid_resource_slot_policy')
    for key, value, default in (('TCD_RESOURCE_SLOT', mode, 'off'),
                                ('TCD_RESOURCE_SLOT_PROTOCOL', protocol, 'v1')):
        if environment.get(key, default if inherited else value) != value:
            raise ValueError('inconsistent_resource_slot_policy')
    return mode, protocol


def _try_lock(fd, operation):
    import fcntl
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        if exc.errno != errno.EWOULDBLOCK:
            raise
        return False
    return True


class ResourceSlot:
    """One arbiter per application, shareable by offline tools on their event loop.

    An admitted section owns an fd until its supervised workers have drained.
    Additional consumers or executors must use the same instance.
    """

    def __init__(self, path=PATH, *, group='tcd-7tg', uid=0, cooldown=1., admit=None, protocol='v1'):
        if protocol not in PROTOCOLS:
            raise ValueError('Invalid resource slot protocol')
        if not math.isfinite(cooldown) or cooldown < 0:
            raise ValueError('Invalid resource slot cooldown')
        self.path, self.group, self.uid = Path(path), group, uid
        self.demand_path = self.path.with_name('tcd-demand.lock') if protocol != 'v1' else None
        self.protocol = protocol
        self.cooldown, self.admit = {'v1': cooldown, 'v2-demand': 1., 'v2': 0.}[protocol], admit
        self.waiters = deque()
        self.owner = None
        self.closed = False
        self.available_at = 0.
        self.established = {}

    def close_admission(self):
        self.closed = True
        if self.protocol == 'v2':
            for ticket in self.waiters:
                ticket.set()

    def _admit(self, check):
        if self.closed or self.admit is not None and not self.admit():
            raise SlotUnavailable('admission_closed')
        if check is not None:
            check()

    def _lock_group(self):
        if sys.platform != 'linux':
            raise SlotUnavailable('linux_required')
        import grp
        return self.group if isinstance(self.group, int) else grp.getgrnam(self.group).gr_gid

    def _open(self, path, gid):
        directory = None
        fd = None
        try:
            # In production /run is a trusted, root-owned, non-writable parent.
            if self.path == PATH:
                run = path.parent.parent.lstat()
                if not stat.S_ISDIR(run.st_mode) or run.st_uid != 0 or run.st_mode & 0o022:
                    raise SlotUnavailable('invalid_parent')
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            _check(os.fstat(directory), stat.S_ISDIR, self.uid, gid, 0o750)
            before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            _check(before, stat.S_ISREG, self.uid, gid, 0o660)
            if before.st_nlink != 1:
                raise SlotUnavailable('invalid_link_count')
            fd = os.open(path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=directory)
            if _identity(before) != _identity(os.fstat(fd)):
                raise SlotUnavailable('replaced_inode')
            self._validate(path, directory, fd, gid)
        except BaseException:
            if fd is not None:
                os.close(fd)
            if directory is not None:
                os.close(directory)
            raise
        return directory, fd

    def _validate(self, path, directory, fd, gid):
        _no_acl(directory)
        _no_acl(fd)
        parent = path.parent.lstat()
        opened = os.fstat(fd)
        current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        _check(parent, stat.S_ISDIR, self.uid, gid, 0o750)
        _check(current, stat.S_ISREG, self.uid, gid, 0o660)
        _check(opened, stat.S_ISREG, self.uid, gid, 0o660)
        if (opened.st_nlink != 1 or current.st_nlink != 1
                or _identity(parent) != _identity(os.fstat(directory)) or _identity(opened) != _identity(current)):
            raise SlotUnavailable('replaced_inode')
        identity = _identity(parent), _identity(opened)
        known = self.established.setdefault(path, identity)
        if known != identity or any(other != path and value[1] == identity[1]
                                    for other, value in self.established.items()):
            raise SlotUnavailable('replaced_inode')

    @asynccontextmanager
    async def reserve_demand(self, *, timeout=WAIT, check=None):
        """Publish shared demand independently of the exclusive slot and its FIFO."""
        if self.demand_path is None:
            yield False
            return
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Invalid resource slot wait')
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        directory = fd = None
        try:
            try:
                self._admit(check)
                gid = self._lock_group()
                import fcntl
                directory, fd = self._open(self.demand_path, gid)
                while loop.time() < deadline:
                    self._admit(check)
                    if _try_lock(fd, fcntl.LOCK_SH):
                        self._validate(self.demand_path, directory, fd, gid)
                        self._admit(check)
                        if loop.time() >= deadline:
                            raise SlotUnavailable('wait_deadline')
                        break
                    await asyncio.sleep(min(deadline - loop.time(), random.uniform(*POLL)))
                else:
                    raise SlotUnavailable('wait_deadline')
            except SlotUnavailable:
                raise
            except (OSError, KeyError) as exc:
                raise SlotUnavailable('invalid_or_unavailable_lock') from exc
            yield True
        finally:
            if fd is not None:
                os.close(fd)
                os.close(directory)

    @asynccontextmanager
    async def hold(self, phase, *, timeout=WAIT, check=None):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Invalid resource slot wait')
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if self.owner is task:
            raise RuntimeError('Nested resource slot section')
        start = loop.time()
        deadline = start + timeout
        ticket = asyncio.Event()
        self.waiters.append(ticket)
        directory = fd = acquired = None
        demand_directory = demand_fd = None
        demand_published = self.demand_path is None
        warned = False
        outcome = 'ok'
        try:
            try:
                gid = self._lock_group()
                import fcntl
                while True:
                    self._admit(check)
                    now = loop.time()
                    if now >= deadline:
                        raise SlotUnavailable('wait_deadline')
                    if not warned and now - start >= NOTICE:
                        warned = True
                        log.warning('resource_slot phase=%s wait_threshold_seconds=%s', phase, NOTICE)
                    if not demand_published:
                        if demand_fd is None:
                            demand_directory, demand_fd = self._open(self.demand_path, gid)
                        demand_published = _try_lock(demand_fd, fcntl.LOCK_SH)
                        if demand_published:
                            self._validate(self.demand_path, demand_directory, demand_fd, gid)
                    if demand_published and self.waiters[0] is ticket and self.owner is None and now >= self.available_at:
                        if demand_fd is not None:
                            self._validate(self.demand_path, demand_directory, demand_fd, gid)
                        if loop.time() >= deadline:
                            raise SlotUnavailable('wait_deadline')
                        if fd is None:
                            directory, fd = self._open(self.path, gid)
                        if _try_lock(fd, fcntl.LOCK_EX):
                            acquired = loop.time()
                            self.owner = task
                            self._validate(self.path, directory, fd, gid)
                            if demand_fd is not None:
                                self._validate(self.demand_path, demand_directory, demand_fd, gid)
                            self._admit(check)
                            if loop.time() >= deadline:
                                raise SlotUnavailable('wait_deadline')
                            break
                    delay = random.uniform(*POLL)
                    if self.waiters[0] is ticket and self.owner is None and now < self.available_at:
                        # Do not add a polling interval to our own cooldown.
                        delay = min(delay, self.available_at - now)
                    delay = min(deadline - now, delay)
                    if self.protocol == 'v2':
                        try:
                            async with asyncio.timeout(delay):
                                await ticket.wait()
                        except TimeoutError:
                            pass
                        ticket.clear()
                    else:
                        await asyncio.sleep(delay)
            except SlotUnavailable:
                raise
            except (OSError, KeyError) as exc:
                raise SlotUnavailable('invalid_or_unavailable_lock') from exc
            yield fd
        except asyncio.CancelledError:
            outcome = 'cancelled'
            raise
        except SlotUnavailable as exc:
            outcome = str(exc)
            raise
        except BaseException:
            outcome = 'failed'
            raise
        finally:
            for descriptor in (fd, directory, demand_fd, demand_directory):
                if descriptor is not None:
                    os.close(descriptor)
            was_head = self.waiters[0] is ticket
            self.waiters.remove(ticket)
            now = loop.time()
            if acquired is not None:
                self.owner = None
                self.available_at = now + self.cooldown
            if was_head and self.waiters and self.protocol == 'v2':
                self.waiters[0].set()
            log.log(logging.INFO if outcome == 'ok' else logging.WARNING,
                    'resource_slot phase=%s wait_ms=%d hold_ms=%d outcome=%s protocol=%s', phase,
                    1000 * ((acquired if acquired is not None else now) - start),
                    1000 * (now - acquired) if acquired is not None else 0, outcome, self.protocol)


_slot = None
_lease = ContextVar('tdb_resource_slot_lease', default=None)


def configure(*, required, cooldown=1., admit=None, protocol='v1'):
    global _slot
    _slot = ResourceSlot(cooldown=cooldown, admit=admit, protocol=protocol) if required else None
    return _slot


def enabled():
    return _slot is not None


@asynccontextmanager
async def reserve_demand(*, check=None):
    if _slot is None:
        yield False
        return
    async with _slot.reserve_demand(check=check) as reserved:
        yield reserved


@asynccontextmanager
async def section(phase, *, timeout=WAIT, check=None):
    if _slot is None:
        yield
        return
    if _lease.get() is not None:
        raise RuntimeError('Nested resource slot section')
    async with _slot.hold(phase, timeout=timeout, check=check) as fd:
        token = _lease.set(fd)
        try:
            yield
        finally:
            _lease.reset(token)


def inherited_fd():
    """Read only at the spawn boundary of an explicitly supervised executor."""
    return _lease.get()


def check_chat(cancelled=None):
    from . import config
    if cancelled is not None and cancelled():
        raise SlotUnavailable('job_cancelled')
    for value in (config.SPOOL_DIR, config.OUT_DIR, config.PUBLIC_HTML_DIR):
        if value:
            path = Path(value)
            while not path.exists() and path != path.parent:
                path = path.parent
            if shutil.disk_usage(path).free < config.HTML_CLEANUP_LOW_BYTES:
                raise SlotUnavailable('disk_reserve')


async def blocking(phase, function, *args, slot_timeout=WAIT, check=None, on_cancel=None, **kwargs):
    from .workers.worker_io import run_blocking
    async with section(phase, timeout=slot_timeout, check=check):
        return await run_blocking(function, *args, on_cancel=on_cancel, **kwargs)
