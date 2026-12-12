"""Cross-application ownership of one supervised Linux flock inode."""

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

PATH = Path('/run/tcd-7tg/resource.lock')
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


class ResourceSlot:
    """One arbiter per application, shareable by offline tools on their event loop.

    An admitted section owns an fd until its supervised workers have drained.
    Additional consumers or executors must use the same instance.
    """

    def __init__(self, path=PATH, *, group='tcd-7tg', uid=0, cooldown=1., admit=None):
        if not math.isfinite(cooldown) or cooldown < 0:
            raise ValueError('Invalid resource slot cooldown')
        self.path, self.group, self.uid = Path(path), group, uid
        self.cooldown, self.admit = cooldown, admit
        self.waiters = deque()
        self.owner = None
        self.closed = False
        self.available_at = 0.
        self.established = None

    def close_admission(self):
        self.closed = True

    def _admit(self, check):
        if self.closed or self.admit is not None and not self.admit():
            raise SlotUnavailable('admission_closed')
        if check is not None:
            check()

    def _open(self, gid):
        directory = None
        fd = None
        try:
            # In production /run is a trusted, root-owned, non-writable parent.
            if self.path == PATH:
                run = self.path.parent.parent.lstat()
                if not stat.S_ISDIR(run.st_mode) or run.st_uid != 0 or run.st_mode & 0o022:
                    raise SlotUnavailable('invalid_parent')
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            _check(os.fstat(directory), stat.S_ISDIR, self.uid, gid, 0o750)
            before = os.stat(self.path.name, dir_fd=directory, follow_symlinks=False)
            _check(before, stat.S_ISREG, self.uid, gid, 0o660)
            if before.st_nlink != 1:
                raise SlotUnavailable('invalid_link_count')
            fd = os.open(self.path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=directory)
            if _identity(before) != _identity(os.fstat(fd)):
                raise SlotUnavailable('replaced_inode')
            self._validate(directory, fd, gid)
        except BaseException:
            if fd is not None:
                os.close(fd)
            if directory is not None:
                os.close(directory)
            raise
        return directory, fd

    def _validate(self, directory, fd, gid):
        _no_acl(directory)
        _no_acl(fd)
        parent = self.path.parent.lstat()
        opened = os.fstat(fd)
        current = os.stat(self.path.name, dir_fd=directory, follow_symlinks=False)
        _check(parent, stat.S_ISDIR, self.uid, gid, 0o750)
        _check(current, stat.S_ISREG, self.uid, gid, 0o660)
        _check(opened, stat.S_ISREG, self.uid, gid, 0o660)
        if (opened.st_nlink != 1 or current.st_nlink != 1
                or _identity(parent) != _identity(os.fstat(directory)) or _identity(opened) != _identity(current)):
            raise SlotUnavailable('replaced_inode')
        identity = _identity(parent), _identity(opened)
        if self.established is not None and self.established != identity:
            raise SlotUnavailable('replaced_inode')
        self.established = identity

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
        ticket = object()
        self.waiters.append(ticket)
        directory = fd = acquired = None
        warned = False
        outcome = 'ok'
        try:
            try:
                import sys
                if sys.platform != 'linux':
                    raise SlotUnavailable('linux_required')
                import fcntl
                import grp
                gid = self.group if isinstance(self.group, int) else grp.getgrnam(self.group).gr_gid
                while True:
                    self._admit(check)
                    now = loop.time()
                    if now >= deadline:
                        raise SlotUnavailable('wait_deadline')
                    if not warned and now - start >= NOTICE:
                        warned = True
                        log.warning('resource_slot phase=%s wait_threshold_seconds=%s', phase, NOTICE)
                    if self.waiters[0] is ticket and self.owner is None and now >= self.available_at:
                        if fd is None:
                            directory, fd = self._open(gid)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pass
                        else:
                            acquired = loop.time()
                            self.owner = task
                            self._validate(directory, fd, gid)
                            self._admit(check)
                            break
                    delay = random.uniform(*POLL)
                    if self.waiters[0] is ticket and self.owner is None and now < self.available_at:
                        # Do not add a polling interval to our own cooldown.
                        delay = min(delay, self.available_at - now)
                    await asyncio.sleep(min(deadline - now, delay))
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
            if fd is not None:
                os.close(fd)
            if directory is not None:
                os.close(directory)
            self.waiters.remove(ticket)
            now = loop.time()
            if acquired is not None:
                self.owner = None
                self.available_at = now + self.cooldown
            log.log(logging.INFO if outcome == 'ok' else logging.WARNING,
                    'resource_slot phase=%s wait_ms=%d hold_ms=%d outcome=%s', phase,
                    1000 * ((acquired if acquired is not None else now) - start),
                    1000 * (now - acquired) if acquired is not None else 0, outcome)


_slot = None
_lease = ContextVar('tdb_resource_slot_lease', default=None)


def configure(*, required, cooldown=1., admit=None):
    global _slot
    _slot = ResourceSlot(cooldown=cooldown, admit=admit) if required else None
    return _slot


def enabled():
    return _slot is not None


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
