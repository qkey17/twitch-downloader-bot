"""Private app-token cache for the Linux service, separate from application data."""
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import time

LOG = logging.getLogger(__name__)


class TokenCache:
    def __init__(self, directory, wall_clock=time.time):
        self.directory = Path(directory)
        self.path = self.directory / 'app-token.json'
        self.wall_clock = wall_clock

    def _private_directory(self):
        # Windows ACLs cannot be established using POSIX chmod; use memory there.
        if os.name != 'posix':
            return False
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise OSError('unsafe OAuth cache directory')
        return True

    def load(self, client_id):
        try:
            if not self._private_directory():
                return None
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 8192):
                    raise OSError('unsafe OAuth cache file')
                data = json.loads(stream.read(8193))
            if not isinstance(data, dict) or data.get('client_id') != client_id:
                return None
            token = data.get('token')
            issued_at, expires_at = data.get('issued_at'), data.get('expires_at')
            now = self.wall_clock()
            if (not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/=-]+', token)
                    or type(issued_at) not in (int, float) or type(expires_at) not in (int, float)
                    or not issued_at <= now < expires_at <= issued_at + 2**31 - 1):
                return None
            return token, expires_at - now
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, OverflowError):
            LOG.warning('Twitch OAuth private cache unavailable')
            return None

    def save(self, client_id, token, remaining):
        temp_path = None
        try:
            if not self._private_directory():
                return
            now = self.wall_clock()
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.directory,
                                             prefix='.token-', delete=False) as stream:
                temp_path = Path(stream.name)
                json.dump({'client_id': client_id, 'token': token, 'issued_at': now,
                           'expires_at': now + remaining}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        except OSError:
            LOG.warning('Twitch OAuth private cache write failed')
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    LOG.warning('Twitch OAuth private cache cleanup failed')

    def clear(self):
        try:
            if self._private_directory():
                self.path.unlink(missing_ok=True)
        except OSError:
            LOG.warning('Twitch OAuth private cache invalidation failed')
