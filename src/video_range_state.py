"""One private, atomically replaced video-operation checkpoint."""
import json
import os
from pathlib import Path
import stat
import tempfile

MAX_STATE = 32 * 1024**2
NAME = '.video-operation.json'


class State:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / NAME

    def read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_uid != self.root.stat().st_uid or
                    (os.name == 'posix' and info.st_mode & 0o077) or info.st_size > MAX_STATE):
                raise OSError('unsafe video checkpoint')
            try:
                result = json.load(file)
                if result['version'] != 1:
                    raise ValueError
                return result
            except (KeyError, ValueError, TypeError, RecursionError) as exc:
                raise OSError('invalid video checkpoint') from exc

    def save(self, operation):
        if operation is None:
            self.path.unlink(missing_ok=True)
        else:
            fd, name = tempfile.mkstemp(prefix='.video-checkpoint-', dir=self.root)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as file:
                    json.dump(operation, file, ensure_ascii=True, separators=(',', ':'))
                    if file.tell() > MAX_STATE:
                        raise OSError('video checkpoint limit')
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
        if os.name == 'posix':
            descriptor = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
