"""The shared protected-channel policy. The lock inode is never replaced."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


class PolicyConflict(ValueError):
    pass


def path(*, database=None):
    if os.name == 'posix':
        import pwd
        uid = os.geteuid()
        if database is not None and database.stat().st_uid != uid:
            raise OSError('Run with the account that owns the application database')
        home = Path(pwd.getpwuid(uid).pw_dir)
    else:
        home = Path.home()
    return home / 'tdb-admin/html-protected-channels.json'


def broadcaster(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) else None


def _private(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (os.name != 'posix' or (info.st_uid == os.geteuid() and not info.st_mode & 0o077)))


def read(policy):
    if policy.parent.resolve() != policy.parent:
        raise OSError('Unsafe policy directory')
    try:
        fd = os.open(policy, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        if os.path.lexists(policy):
            raise OSError('Unsafe missing policy target') from None
        return set(), hashlib.sha256(b'').hexdigest()
    with os.fdopen(fd, 'rb') as source:
        opened, named = os.fstat(source.fileno()), policy.lstat()
        if not _private(opened) or not _private(named) or not os.path.samestat(opened, named):
            raise OSError('Unsafe policy file')
        raw = source.read()
    try:
        ids = json.loads(raw)
        if not isinstance(ids, list) or any(broadcaster(value) is None for value in ids):
            raise ValueError
    except (ValueError, RecursionError):
        raise OSError('Invalid channel policy') from None
    return {broadcaster(value) for value in ids}, hashlib.sha256(raw).hexdigest()


@contextmanager
def locked(policy, *, exclusive=False):
    directory = policy.parent
    info = directory.lstat()
    if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode)
            or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise OSError('Unsafe policy directory')
    marker = policy.with_suffix('.lock')
    fd = os.open(marker, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        opened, named = os.fstat(fd), marker.lstat()
        if not _private(opened) or not _private(named) or not os.path.samestat(opened, named):
            raise OSError('Unsafe policy lock')
        if os.name == 'posix':
            import fcntl
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        else:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        yield read(policy)
    finally:
        os.close(fd)


def change(policy, channel, enabled, revision, *, check=lambda: None):
    if not isinstance(channel, str) or broadcaster(channel) != channel or type(enabled) is not bool:
        raise ValueError('Invalid policy change')
    with locked(policy, exclusive=True) as (channels, current):
        check()
        if (channel in channels) == enabled:
            return
        if current != revision:
            raise PolicyConflict('Channel policy changed')
        if enabled:
            channels.add(channel)
        else:
            channels.remove(channel)
        fd, name = tempfile.mkstemp(prefix='.html-protection-', dir=policy.parent)
        stage = Path(name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                json.dump(sorted(channels, key=int), output, indent=2)
                output.write('\n')
                output.flush()
                os.fsync(output.fileno())
            check()
            os.replace(stage, policy)
            if os.name == 'posix':
                folder = os.open(policy.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        finally:
            stage.unlink(missing_ok=True)


def channel_for_result(con, row):
    """A known ID on the exact result and no conflicting evidence for its VOD."""
    def channel(encoded):
        try:
            return broadcaster(json.loads(encoded).get('channel_id'))
        except (AttributeError, ValueError, TypeError, RecursionError):
            return None

    known = channel(row['meta_json'])
    if known is None:
        return None
    for vod, raw in con.execute("""SELECT vod_id, meta_json FROM html_results
        WHERE fmt='html_online' AND (vod_id=? OR html_ref=? OR (root=? AND filename=?))""",
        (row['vod_id'], row['html_ref'], row['root'], row['filename'])):
        if vod != row['vod_id'] or channel(raw) not in (None, known):
            return None
    return known
