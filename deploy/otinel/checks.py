"""Bounded, independent read-only diagnostic probes for Oracle."""
import asyncio
import json
import os
import re
import socket
import stat
import struct
import time
from pathlib import Path

PROCESS = {'running', 'stopped', 'unknown', 'not_applicable'}
READINESS = {'ready', 'not_ready', 'unknown'}
REASONS = {'process_stopped', 'readiness_timeout', 'dependency_unavailable',
           'http_error', 'check_failed', 'not_checked'}
EDITOR = 'https://seventelegram.duckdns.org'
HELPER = '/run/otinel-tcd-status.sock'
MAINTENANCE = Path('/run/tdb-maintenance/control.sock')
SYSTEMCTL = '/usr/bin/systemctl'
CURL = '/usr/bin/curl'
PYTHON = '/usr/bin/python3'
UNREAPED = set()


class CommandFailure(OSError):
    def __init__(self, code):
        super().__init__('command failed')
        self.code = code


def result(process, readiness, reason=None):
    value = dict(process=process, readiness=readiness)
    if reason:
        value['reason'] = reason
    return value


def valid(value):
    return (isinstance(value, dict) and set(value) <= {'process', 'readiness', 'reason'}
            and isinstance(value.get('process'), str) and value['process'] in PROCESS
            and isinstance(value.get('readiness'), str) and value['readiness'] in READINESS
            and ('reason' not in value or isinstance(value['reason'], str) and value['reason'] in REASONS))


def unique(pairs):
    output = {}
    for key, value in pairs:
        if key in output:
            raise ValueError('duplicate field')
        output[key] = value
    return output


async def command(argv, seconds, bound=16384):
    """The argv is constructed exclusively from fixed local probes."""
    UNREAPED.difference_update(p for p in tuple(UNREAPED) if p.returncode is not None)
    if UNREAPED:
        raise OSError('previous probe has not retired')
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
    async def read():
        data = bytearray()
        while True:
            chunk = await proc.stdout.read(min(4096, bound + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > bound:
                raise ValueError('output bound')
        code = await proc.wait()
        if code != 0:
            raise CommandFailure(code)
        return bytes(data)
    try:
        return await asyncio.wait_for(read(), seconds)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 0.5)
            except TimeoutError:
                UNREAPED.add(proc)


async def unit(name):
    if name not in ('tdb.service', '7tg.service'):
        raise ValueError('unknown unit')
    raw = await command((SYSTEMCTL, '--no-pager', 'show', name, '-p', 'LoadState',
                         '-p', 'ActiveState', '-p', 'SubState', '-p', 'MainPID',
                         '-p', 'InvocationID'), 2, 2048)
    data = dict(line.split('=', 1) for line in raw.decode('ascii').splitlines())
    if set(data) != {'LoadState', 'ActiveState', 'SubState', 'MainPID', 'InvocationID'}:
        raise ValueError('unit properties')
    return data


def process(data):
    if data['LoadState'] != 'loaded':
        return 'unknown'
    pid = int(data['MainPID'])
    if data['ActiveState'] == 'active' and data['SubState'] == 'running' and pid > 0:
        return 'running'
    if data['ActiveState'] in ('inactive', 'failed') and pid == 0:
        return 'stopped'
    return 'unknown'


async def process_only(name):
    try:
        return process(await unit(name))
    except (OSError, ValueError, TimeoutError):
        return 'unknown'


async def oracle():
    # ProtectSystem=full leaves the root mount itself unchanged. This is a
    # necessary-function test, not a write probe or an application health test.
    try:
        raw = await command((PYTHON, '-I', '-S', '-B', '-c',
                             "import os; s=os.statvfs('/'); print(int(not(s.f_flag & os.ST_RDONLY) and s.f_bavail>0 and s.f_favail>0))"), 2, 16)
        if raw.strip() == b'0':
            return result('not_applicable', 'not_ready', 'dependency_unavailable')
        if raw.strip() != b'1':
            return result('not_applicable', 'unknown', 'check_failed')
        version = await command((SYSTEMCTL, '--no-pager', 'show', '-p', 'Version', '--value'), 2, 512)
        if not version.strip():
            return result('not_applicable', 'unknown', 'check_failed')
        return result('not_applicable', 'ready')
    except TimeoutError:
        return result('not_applicable', 'unknown', 'readiness_timeout')
    except (OSError, ValueError):
        return result('not_applicable', 'unknown', 'check_failed')


async def seven():
    # READY=1 is only a bootstrap acknowledgement. No current functional
    # signal exists; do not infer readiness from the supervisor's state.
    return result(await process_only('7tg.service'), 'unknown', 'not_checked')


async def editor_http(path):
    if path not in ('/', '/readyz'):
        raise ValueError('unknown editor route')
    try:
        raw = await command((CURL, '-q', '--silent', '--noproxy', '*', '--proto', '=https',
                             '--connect-timeout', '2', '--max-time', '4', '--max-filesize', '16384',
                             '--write-out', '\n%{http_code}\n%{content_type}', EDITOR + path), 5, 16640)
    except CommandFailure as error:
        if error.code == 28:  # curl operation timed out
            raise TimeoutError() from None
        raise
    body, status, mime = raw.rsplit(b'\n', 2)
    return int(status), mime.decode('ascii').split(';', 1)[0], body


async def editor():
    responses = await asyncio.gather(editor_http('/readyz'), editor_http('/'), return_exceptions=True)
    for reply in responses:
        if not isinstance(reply, BaseException) and reply[0] != 200:
            return result('not_applicable', 'not_ready', 'http_error')
    if any(isinstance(reply, TimeoutError) for reply in responses):
        return result('not_applicable', 'unknown', 'readiness_timeout')
    if any(isinstance(reply, BaseException) for reply in responses):
        return result('not_applicable', 'unknown', 'check_failed')
    ready, page = responses
    try:
        if ready[1] != 'application/json' or json.loads(ready[2], object_pairs_hook=unique) != {'ready': True}:
            return result('not_applicable', 'not_ready', 'check_failed')
        if page[1] != 'text/html' or b'<title>' not in page[2] or b'src="/app.mjs"' not in page[2]:
            return result('not_applicable', 'not_ready', 'check_failed')
    except (ValueError, UnicodeError):
        return result('not_applicable', 'not_ready', 'check_failed')
    return result('not_applicable', 'ready')


async def socket_reply(path, *, request=None, peer=None):
    reader, writer = await asyncio.open_unix_connection(str(path), limit=4096)
    try:
        if peer is not None:
            sock = writer.get_extra_info('socket')
            actual = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if actual[:2] != peer:
                raise ValueError('unexpected peer')
        if request is not None:
            writer.write(request)
            await writer.drain()
        line = await reader.readuntil(b'\n')
        if len(line) > 4096:
            raise ValueError('reply bound')
        return json.loads(line, object_pairs_hook=unique)
    finally:
        writer.close()
        await writer.wait_closed()


def classify_status(data, pid):
    if (not isinstance(data, dict)
            or set(data) != {'version', 'status', 'pid', 'token', 'committed', 'running'}
            or type(data['version']) is not int or data['version'] != 1
            or type(data['pid']) is not int or data['pid'] != pid
            or type(data['committed']) is not bool or type(data['running']) is not bool
            or data['status'] != ('running' if data['running'] else 'unavailable')
            or data['token'] is not None and (
                not isinstance(data['token'], str) or not re.fullmatch('[0-9a-f]{32}', data['token']))
            or data['committed'] and data['token'] is None):
        raise ValueError('invalid maintenance response')
    if data['running'] and not data['committed'] and data['token'] is None:
        return result('running', 'ready')
    return result('running', 'not_ready', 'dependency_unavailable')


async def tcd_status():
    """Runs only as the TCD owner in the constrained socket-activated helper."""
    try:
        before = await unit('tdb.service')
        state = process(before)
    except (OSError, ValueError, TimeoutError):
        return result('unknown', 'unknown', 'check_failed')
    if state == 'stopped':
        return result(state, 'not_ready', 'process_stopped')
    if state != 'running':
        return result(state, 'unknown', 'not_checked')
    try:
        pid = int(before['MainPID'])
        if not re.fullmatch('[0-9a-f]{32}', before['InvocationID']):
            raise ValueError('invalid invocation')
        for path, predicate in ((MAINTENANCE.parent, stat.S_ISDIR), (MAINTENANCE, stat.S_ISSOCK)):
            info = path.lstat()
            if not predicate(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('unsafe maintenance path')
        reply = await asyncio.wait_for(socket_reply(
            MAINTENANCE, request=b'{"version":1,"action":"status"}\n',
            peer=(pid, os.geteuid())), 2)
        after = await unit('tdb.service')
        if before != after:
            return result(process(after), 'unknown', 'check_failed')
        return classify_status(reply, pid)
    except TimeoutError:
        return result(state, 'unknown', 'readiness_timeout')
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return result(state, 'unknown', 'check_failed')


async def tcd():
    try:
        info = Path(HELPER).lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0
                or info.st_gid != os.getegid() or stat.S_IMODE(info.st_mode) != 0o660):
            raise ValueError('unsafe helper socket')
        value = await asyncio.wait_for(socket_reply(HELPER), 7)
        if not valid(value) or value['process'] == 'not_applicable':
            raise ValueError('helper response')
        return value
    except TimeoutError:
        return result(await process_only('tdb.service'), 'unknown', 'readiness_timeout')
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return result(await process_only('tdb.service'), 'unknown', 'check_failed')


async def collect(probes=None):
    probes = probes if probes is not None else {'oracle': oracle, 'tcd': tcd, '7tg': seven, 'editor': editor}
    keys = ('oracle', 'tcd', '7tg', 'editor')

    async def observe(key):
        fallback = 'not_applicable' if key in ('oracle', 'editor') else 'unknown'
        try:
            value = await asyncio.wait_for(probes[key](), 10)
            if not valid(value):
                raise ValueError('invalid probe')
        except TimeoutError:
            value = result(fallback, 'unknown', 'readiness_timeout')
        except Exception:
            value = result(fallback, 'unknown', 'check_failed')
        return dict(observed_at=int(time.time()), **value)

    values = await asyncio.gather(*(observe(key) for key in keys))
    generated = int(time.time())
    if any(value['observed_at'] > generated for value in values):
        raise ValueError('clock changed')
    return dict(version=1, generated_at=generated, services=dict(zip(keys, values)))
