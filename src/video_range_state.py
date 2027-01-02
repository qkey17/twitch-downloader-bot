"""Private active fence and per-user parked checkpoints."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from src.file_lock import try_lock_file
from src.additional_video import provider

MAX_STATE = 32 * 1024**2
NAME = '.video-operation.json'
MAX_PARKED = 64
PARKED = re.compile(r'\.video-owner-([1-9][0-9]{0,18})\.json')

@contextmanager
def open_checkpoint(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        yield None
        return
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != path.parent.stat().st_uid
                or (os.name == 'posix' and info.st_mode & 0o077) or info.st_size > limit):
            raise OSError('unsafe upload checkpoint')
        yield file


class State:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / NAME

    @staticmethod
    def user_name(owner):
        if type(owner) is not int or not 0 < owner <= 2**63 - 1:
            raise OSError('invalid video user')
        return f'.video-owner-{owner}.json'

    @contextmanager
    def metadata(self):
        fd = os.open(self.root / '.video-meta.lock',
                     os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'r+b') as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_uid != self.root.stat().st_uid or
                    (os.name == 'posix' and info.st_mode & 0o077) or not try_lock_file(handle)):
                raise OSError('video metadata busy')
            yield

    def saved(self, owner):
        operation = self.read(self.root / self.user_name(owner))
        if operation is not None and (operation['owner'], operation['chat']) != (owner, owner):
            raise OSError('invalid parked video checkpoint')
        if operation is not None and not self.can_park(operation):
            raise OSError('unsafe parked video checkpoint')
        return operation

    @staticmethod
    def can_park(operation):
        delivery = operation['sending']
        return (operation['settle_free'] is None
                and (delivery is None or delivery.get('released') is True))

    def check_capacity(self, excluding=None):
        count = size = 0
        for path in self.root.iterdir():
            if path != excluding and PARKED.fullmatch(path.name):
                count += 1
                size += path.lstat().st_size
        if count >= MAX_PARKED or size > MAX_STATE:
            raise OSError('video checkpoint capacity')

    def park(self, operation):
        target = self.root / self.user_name(operation['owner'])
        if target.exists() or target.is_symlink():
            raise OSError('duplicate parked video checkpoint')
        os.replace(self.path, target)
        self.sync()

    def activate(self, operation, *, disk_budget=None):
        source = self.root / self.user_name(operation['owner'])
        self.check_capacity(excluding=source)
        if self.path.exists() or self.path.is_symlink():
            raise OSError('video fence occupied')
        if not self.can_park(operation):
            raise OSError('unsafe video checkpoint activation')
        if disk_budget is not None:
            # Replace the parked record before moving it. A failed write or
            # move leaves a single checkpoint with the same delivery cursor.
            operation = dict(operation, disk_budget=disk_budget)
            self.save(operation, path=source)
        os.replace(source, self.path)
        self.sync()
        return operation

    def discard(self, owner):
        (self.root / self.user_name(owner)).unlink()
        self.sync()

    def read(self, path=None):
        with open_checkpoint(self.path if path is None else path, MAX_STATE) as file:
            if file is None:
                return None
            try:
                result = json.load(file)
                if (type(result) is not dict or result['version'] != 1 or
                        type(result['owner']) is not int or result['chat'] != result['owner'] or
                        not 0 < result['owner'] <= 2**63 - 1 or
                        not isinstance(result['id'], str) or not re.fullmatch(r'[0-9a-f]{32}', result['id']) or
                        type(result['cursor']) is not int or result['cursor'] < 0 or
                        ('live' in result and (result['live'] is not True or
                         not isinstance(result.get('anchor'), str) or
                         not re.fullmatch(r'[0-9a-f]{64}', result['anchor']) or
                         type(result.get('total')) is not int or not 0 < result['total'] or
                         result['cursor'] > result['total'])) or
                        type(result['confirmed']) is not list or
                        (result['sending'] is not None and type(result['sending']) is not dict) or
                        (result['settle_free'] is not None and
                         (type(result['settle_free']) is not list or
                          not 1 <= len(result['settle_free']) <= 2 or
                          any(type(value) is not int or value < 0 for value in result['settle_free'])))):
                    raise ValueError
                if 'topic_id' in result:
                    thread = result['topic_id']
                    if ('live' in result or result['interval'] != [0, result['duration']]
                            or type(result['chat']) is not int
                            or not (type(thread) is int and thread > 0 or
                                    (thread in (None, 'creating') and not result['cursor']
                                     and not result['confirmed'] and result['sending'] is None))):
                        raise ValueError
                if 'source' in result:
                    identity = provider.source_identity(result['source'])
                    if (result.get('vod') is not None or 'live' in result
                            or type(result['duration']) is not int or result['duration'] != identity.duration):
                        raise ValueError
                return result
            except (KeyError, ValueError, TypeError, RecursionError, OverflowError) as exc:
                raise OSError('invalid video checkpoint') from exc

    def save(self, operation, *, path=None):
        path = self.path if path is None else path
        if operation is None:
            path.unlink(missing_ok=True)
        else:
            fd, name = tempfile.mkstemp(prefix='.video-checkpoint-', dir=self.root)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as file:
                    json.dump(operation, file, ensure_ascii=True, separators=(',', ':'))
                    if file.tell() > MAX_STATE:
                        raise OSError('video checkpoint limit')
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
        self.sync()

    def sync(self):
        if os.name == 'posix':
            descriptor = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
