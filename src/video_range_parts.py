"""Acquire, plan and verify one MP4 part at a time."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache, partial
import hashlib
import logging
import os
import time

from src import resource_slot

from src.twitch_api import video_hls as hls
from src.video_range_index import DISCONTINUITY, GAP, SECOND
from src.workers.worker_io import finish, run_blocking
from src.video_timing import count, measure, timed

PACKETS = 200_000
WINDOW = 2560 * 1024**2
MAX_INIT = 4 * 1024**2
MAX_PART_SEGMENTS = 1800
VERIFY_TIMEOUT = 600
MUX_TIMEOUT = 480
SOURCE_TIMEOUT = 2400
MEDIA_SLOT_WAIT = 180
SOURCE_BATCH_SECONDS = 1.5
PREFETCH = 3
IO_SIZE = 128 * 1024
DISK_EXCESS = 32 * 1024**2
PART_ERROR = 'MP4 не прошёл проверку полноты и начала воспроизведения.'
CORRUPT_SOURCE = 'FFmpeg обнаружил повреждённый пакет в исходной дорожке Twitch.'
log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Media:
    counts: tuple
    config: tuple
    key: bool
    ends: tuple
    size: int = 0
    duration: float = 0


@dataclass(frozen=True, slots=True)
class Part:
    next_cursor: int
    start: Decimal
    end: Decimal
    width: int
    height: int
    size: int
    ratio: float
    digest: str
    duration: float


async def _discard(stream):
    while await stream.read(IO_SIZE):
        pass


async def _terminate(process, diagnostic=None):
    # Drain unread pipes concurrently with TERM/KILL and wait(). A live
    # diagnostic already owns stderr, so there must be only one reader.
    drains = []
    if process.stdout is not None:
        drains.append(asyncio.create_task(_discard(process.stdout)))
    if process.stderr is not None and (diagnostic is None or diagnostic.done()):
        drains.append(asyncio.create_task(_discard(process.stderr)))
    try:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if drains:
            await asyncio.gather(*drains)
    finally:
        for drain in drains:
            if not drain.done():
                drain.cancel()
        if drains:
            await asyncio.gather(*drains, return_exceptions=True)


async def _finish_media(process, feed=None, diagnostic=None, exited=None):
    if feed is not None and not feed.done():
        feed.cancel()
    try:
        await _terminate(process, diagnostic)
    finally:
        await asyncio.gather(*(task for task in (feed, diagnostic, exited) if task is not None),
                             return_exceptions=True)


async def _spawn(*args, lease=None, **kwargs):
    count(args[0] + '_starts')
    env = {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'WINDIR') if key in os.environ}
    if os.name == 'posix':
        fds = tuple(dict.fromkeys(fd for fd in (lease, resource_slot.inherited_fd()) if fd is not None))
        if fds:
            kwargs['pass_fds'] = fds
    task = asyncio.create_task(asyncio.create_subprocess_exec(*args, env=env, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def abort_spawn():
            try:
                process = await task
            except Exception:
                return
            await _terminate(process)

        await finish(abort_spawn())
        raise


@asynccontextmanager
async def _media_phase(phase, guard):
    # Check each operation's existing budgets as well as the dynamic job
    # admission before spawn. Network and SegmentGate are outside this scope.
    async with resource_slot.section(phase, timeout=MEDIA_SLOT_WAIT, check=guard):
        yield




def _ts_pid(data, pos):
    return ((data[pos + 1] & 31) << 8) | data[pos + 2]


_TS_PACKET = 188
_TS_BLOCK = IO_SIZE // _TS_PACKET * _TS_PACKET
_EMPTY_ADAPTATION = bytes((183, 0)) + b'\xff' * 182


def _ts_padding(path):
    # Recognize only terminal adaptation fields filled with stuffing bytes.
    # Their invalid counter increments must not mark the previous PES corrupt.
    size = path.stat().st_size
    if size % _TS_PACKET:
        return None
    with path.open('rb') as file:
        base = max(0, size - _TS_BLOCK)
        file.seek(base)
        data = file.read(_TS_BLOCK)
    tail = len(data)
    steps = {}
    while tail >= _TS_PACKET:
        pos = tail - _TS_PACKET
        if (data[pos] != 0x47 or data[pos + 1] & 0xe0 or data[pos + 3] & 0xf0 != 0x20
                or data[pos + 4:tail] != _EMPTY_ADAPTATION):
            break
        pid = _ts_pid(data, pos)
        steps.setdefault(pid, []).append(data[pos + 3] & 15)
        tail = pos
    if not steps or not tail:
        return None

    affected = set()
    unseen = set(steps)
    for pos in range(tail - _TS_PACKET, -1, -_TS_PACKET):
        if data[pos] != 0x47:
            return None
        pid = _ts_pid(data, pos)
        if pid not in unseen:
            continue
        if not data[pos + 3] & 0x10:
            return None
        last = data[pos + 3] & 15
        values = steps[pid][::-1]
        if all(cc == (last + i) & 15 for i, cc in enumerate(values, 1)):
            affected.add(pid)
        elif any(cc != last for cc in values):
            return None
        unseen.remove(pid)
        if not unseen:
            return (base + tail, affected) if affected else None
    return None


@lru_cache(maxsize=64)
def _counter_tables(pid, shift):
    return (
        bytes(255 if (code & 31) == pid >> 8 else 0 for code in range(256)),
        bytes(255 if code == pid & 255 else 0 for code in range(256)),
        bytes((code & 240) | ((code - shift) & 15) for code in range(256)),
    )


def _shift_counter_headers(data, offsets):
    if not offsets:
        return data
    # One byte per TS packet in each column. Apply the counter lookup only
    # where both PID bytes match; all other header bits and payload stay intact.
    high = data[1::_TS_PACKET]
    low = data[2::_TS_PACKET]
    headers = data[3::_TS_PACKET]
    result = int.from_bytes(headers, 'little')
    for pid, shift in offsets.items():
        if shift:
            upper, lower, correction = _counter_tables(pid, shift)
            mask = int.from_bytes(high.translate(upper), 'little') & int.from_bytes(low.translate(lower), 'little')
            shifted = int.from_bytes(headers.translate(correction), 'little')
            result = (result & ~mask) | (shifted & mask)
    data[3::_TS_PACKET] = result.to_bytes(len(headers), 'little')
    return data


def _ts_chunks(file, offsets, padding):
    tail, affected = padding or (None, ())
    base = 0
    while data := file.read(_TS_BLOCK):
        crosses_tail = tail is not None and base + len(data) > tail
        if offsets or crosses_tail:
            if len(data) % _TS_PACKET:
                raise hls.VideoError('Некорректная длина транспортного сегмента Twitch.')
            if data[::_TS_PACKET].count(0x47) != len(data) // _TS_PACKET:
                raise hls.VideoError('Нарушено выравнивание транспортных пакетов Twitch.')
            data = bytearray(data)
            if crosses_tail:
                boundary = max(0, tail - base)
                prefix = _shift_counter_headers(data[:boundary], offsets)
                suffix = data[boundary:]
                for pos in range(0, len(suffix), _TS_PACKET):
                    pid = _ts_pid(suffix, pos)
                    if pid in affected:
                        offsets[pid] = (offsets.get(pid, 0) + 1) & 15
                    shift = offsets.get(pid, 0)
                    if shift:
                        header = suffix[pos + 3]
                        suffix[pos + 3] = (header & 0xf0) | ((header - shift) & 15)
                data = prefix + suffix
            else:
                _shift_counter_headers(data, offsets)
        yield data
        base += len(data)

async def _feed(pipe, paths, padding=None):
    offsets = {}
    try:
        for path in paths:
            with path.open('rb') as file:
                chunks = _ts_chunks(file, offsets, padding.get(path)) if padding else iter(lambda: file.read(IO_SIZE), b'')
                while True:
                    with measure('ts_normalized_read' if padding else 'pipe_source_read'):
                        data = await run_blocking(next, chunks, None)
                    if data is None:
                        break
                    count('source_feed_bytes', len(data))
                    with measure('pipe_write'):
                        pipe.write(data)
                        await pipe.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The process status and packet checks decide whether the input was consumed.
        pass
    finally:
        pipe.close()


def _format_args(init):
    return ['-protocol_whitelist', 'pipe', '-f', 'mov' if init else 'mpegts', '-i', 'pipe:0']


async def _probe(input_args, paths, lease, guard):
    is_ts = bool(paths) and 'mpegts' in input_args
    source = ('mpegts' if is_ts else 'fmp4') if paths else 'mp4'
    reason = 'packet_fields'
    proc = await _spawn(
        'ffprobe', '-v', 'error', *input_args, '-show_data_hash', 'sha256',
        '-show_entries', 'packet=stream_index,dts,duration,flags:'
        'stream=index,codec_name,codec_type,profile,width,height,level,sample_rate,channels,channel_layout,time_base,extradata_hash:'
        'format=duration', '-of', 'compact', lease=lease,
        stdin=asyncio.subprocess.PIPE if paths else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    feed = asyncio.create_task(_feed(proc.stdin, paths)) if paths else None
    counts, streams, extrema, keys, jumps = {}, {}, {}, {}, {}
    duration = 0
    total = 0
    try:
        while raw := await proc.stdout.readline():
            line = raw.decode('utf-8').strip().split('|')
            kind, *fields = line
            if kind == 'packet':
                info = dict(field.split('=', 1) for field in fields if '=' in field)
                stream = int(info['stream_index'])
                if stream > 8:
                    raise ValueError
                dts = int(info['dts'])
                ticks = int(info.get('duration', '0')) if info.get('duration') != 'N/A' else 0
                if ticks < 0:
                    raise ValueError
                if stream not in counts:
                    counts[stream] = 0
                    extrema[stream] = (dts, dts, ticks)
                    keys[stream] = 'K' in info.get('flags', '')
                    jumps[stream] = 0
                first, previous, previous_ticks = extrema[stream]
                if dts <= previous and counts[stream]:
                    raise ValueError
                if counts[stream]:
                    jumps[stream] = max(jumps[stream], dts - previous - previous_ticks)
                extrema[stream] = (first, dts, ticks)
                counts[stream] += 1
                total += 1
                if total > PACKETS:
                    raise hls.VideoError('Часть превышает безопасный предел числа медиапакетов.')
                if total % 1024 == 0:
                    guard(proc.pid)
                    await asyncio.sleep(0)
            elif kind in ('stream', 'format'):
                info = dict(field.split('=', 1) for field in fields if '=' in field)
                if kind == 'stream':
                    streams[int(info['index'])] = info
                elif info.get('duration') not in ('N/A', None):
                    duration = float(info['duration'])
        if feed:
            await feed
        reason = 'ffprobe_exit'
        if await proc.wait():
            raise ValueError
        reason = 'stream_layout'
        # MPEG-TS can include Twitch timed metadata. The muxer maps A/V
        # explicitly. Keep all packet input within the existing probe budget.
        metadata = {i for i, stream in streams.items()
                    if is_ts and stream.get('codec_type') == 'data'
                    and stream.get('codec_name') == 'timed_id3'}
        indexes = sorted(streams.keys() - metadata, key=lambda i: streams[i]['codec_name'], reverse=True)
        if len(metadata) > 1 or len(indexes) != 2 or set(indexes) != counts.keys() - metadata:
            raise ValueError
        video, audio = (streams[i] for i in indexes)
        if (video['codec_name'], audio['codec_name']) != ('h264', 'aac'):
            raise ValueError
        reason = 'stream_time_base'
        ends = []
        for i in indexes:
            num, denom = map(int, streams[i]['time_base'].split('/'))
            factor = num / denom
            first, last, ticks = extrema[i]
            if jumps[i] * factor > .75:
                raise hls.VideoError('В медиапотоке обнаружен разрыв временной шкалы.')
            ends.append((first * factor, (last + ticks) * factor))
        signature = tuple(stream.get(key, '') for stream in (video, audio) for key in (
            'profile', 'width', 'height', 'level', 'sample_rate', 'channels', 'channel_layout', 'extradata_hash'))
        return Media(tuple(counts[i] for i in indexes), signature, keys[indexes[0]], tuple(ends),
                     duration=duration)
    except (KeyError, ValueError, OverflowError, ZeroDivisionError, UnicodeError):
        log.warning('video_probe_rejected source=%s reason=%s', source, reason)
        raise hls.VideoError(PART_ERROR) from None
    finally:
        await finish(_finish_media(proc, feed))


async def _mux_diagnostic(stream):
    # Match only a fixed marker and drain the rest. Never log raw FFmpeg stderr.
    marker = b'corrupt input packet'
    tail = b''
    corrupt = False
    while chunk := await stream.read(IO_SIZE):
        text = tail + chunk
        corrupt |= marker in text
        tail = text[-(len(marker) - 1):]
    return corrupt


@timed('mux')
async def _mux(paths, initialization, output, lease, guard, *, padding=None):
    proc = await _spawn(
        'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-xerror',
        *_format_args(initialization), '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
        '-movflags', '+faststart', '-fs', str(hls.MAX_VIDEO_BYTES + DISK_EXCESS // 2), '-y', str(output),
        lease=lease, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE)
    feed = asyncio.create_task(_feed(proc.stdin, paths, padding))
    diagnostic = asyncio.create_task(_mux_diagnostic(proc.stderr))
    exited = asyncio.create_task(proc.wait())
    try:
        async with asyncio.timeout(MUX_TIMEOUT):
            while proc.returncode is None:
                guard(proc.pid)
                if output.exists() and output.stat().st_size > hls.MAX_VIDEO_BYTES + DISK_EXCESS:
                    raise hls.VideoError('Кандидат MP4 превысил рабочий бюджет.')
                await asyncio.wait({exited}, timeout=.25)
            await feed
            corrupt = await diagnostic
            if proc.returncode:
                log.warning('video_mux_rejected reason=%s exit=%s',
                            'corrupt_input_packet' if corrupt else 'ffmpeg_exit', proc.returncode)
                raise hls.VideoError(CORRUPT_SOURCE if corrupt else 'Не удалось собрать цельный MP4.')
            if not output.is_file():
                log.warning('video_mux_rejected reason=missing_output')
                raise hls.VideoError('Не удалось собрать цельный MP4.')
    finally:
        await finish(_finish_media(proc, feed, diagnostic, exited))


async def _hash_media(input_args, paths, padding, fingerprints, lease, guard):
    # Filter only the proof stream. The actual MP4 retains its unfiltered media.
    proc = await _spawn(
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', *input_args,
        '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
        '-bsf:v', 'h264_mp4toannexb,filter_units=pass_types=1-5',
        '-bsf:a', 'aac_adtstoasc', '-f', 'framehash', 'pipe:1',
        lease=lease, stdin=asyncio.subprocess.PIPE if paths else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    feed = asyncio.create_task(_feed(proc.stdin, paths, padding)) if paths else None
    count = 0
    seen = set()
    try:
        while raw := await proc.stdout.readline():
            if raw.startswith(b'#'):
                continue
            index, _, _, _, size, digest, *_ = raw.split(b',')
            if int(size) <= 0 or index.strip() not in (b'0', b'1'):
                raise ValueError
            packet_hash = bytes.fromhex(digest.strip().decode('ascii'))
            if len(packet_hash) != 32:
                raise ValueError
            stream = int(index)
            fingerprints[stream].update(packet_hash)
            seen.add(stream)
            count += 1
            if count > PACKETS:
                raise ValueError
            if count % 1024 == 0:
                guard(proc.pid)
                await asyncio.sleep(0)
        if feed:
            await feed
        if await proc.wait() or seen != {0, 1}:
            raise ValueError
    except (ValueError, UnicodeError):
        log.warning('video_mp4_rejected reason=media_fingerprint_probe')
        raise hls.VideoError(PART_ERROR) from None
    finally:
        await finish(_finish_media(proc, feed))


@timed('fingerprint')
async def _check_media(output, paths, padding, lease, guard):
    result = [hashlib.sha256(), hashlib.sha256()]
    async with _media_phase('mp4_packet_hash', guard):
        await _hash_media(['-i', str(output)], (), None, result, lease, guard)
    expected = tuple(h.digest() for h in result)
    source = [hashlib.sha256(), hashlib.sha256()]
    ready = iter(paths)
    loop = asyncio.get_running_loop()
    path = next(ready, None)
    while path is not None:
        async with _media_phase('source_packet_hash_batch', guard):
            until = loop.time() + 1.5
            while path is not None:
                await _hash_media(_format_args(None), [path], padding, source, lease, guard)
                path = next(ready, None)
                if loop.time() >= until:
                    break
    if tuple(h.digest() for h in source) != expected:
        log.warning('video_mp4_rejected reason=media_fingerprint_mismatch')
        raise hls.VideoError(PART_ERROR)

async def _verify(output, expected, duration, lease, guard, *, paths=(), padding=None):
    deadline = asyncio.timeout(VERIFY_TIMEOUT)
    stage = 'mp4_probe'
    try:
        async with deadline:
            with measure('mp4_probe'):
                async with _media_phase('mp4_probe', guard):
                    media = await _probe(['-i', str(output)], (), lease, guard)
            # Boundary AUD/SEI may occupy a separate packet in the individual
            # TS demuxer but be attached to the next picture in a continuous stream.
            counts_match = media.counts == expected
            if padding:
                counts_match = media.counts[1] == expected[1] and media.counts[0] <= expected[0]
            if not media.key or not counts_match or abs(media.duration - duration) > 2:
                log.warning('video_mp4_rejected keyframe=%s packets_match=%s duration_delta=%.3f',
                            media.key, counts_match, media.duration - duration)
                raise hls.VideoError(PART_ERROR)
            if padding:
                stage = 'packet_fingerprint'
                await _check_media(output, paths, padding, lease, guard)
            # Check the independent start and that the faststart sample tables support seeking.
            with measure('decode_checks'):
                for point in (0, duration / 2):
                    stage = 'decode_start' if point == 0 else 'decode_seek'
                    async with _media_phase('mp4_decode', guard):
                        proc = await _spawn(
                            'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-ss', str(point), '-threads', '2',
                            '-i', str(output), '-map', '0:v:0', '-map', '0:a:0', '-t', '0.2', '-f', 'null', '-',
                            lease=lease, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL)
                        try:
                            if await proc.wait():
                                log.warning('video_mp4_rejected reason=decode phase=%s',
                                            'start' if point == 0 else 'seek')
                                raise hls.VideoError(PART_ERROR)
                        finally:
                            await finish(_finish_media(proc))
            width, height = map(int, media.config[1:3])
            if min(width, height) <= 0:
                log.warning('video_mp4_rejected reason=invalid_dimensions')
                raise hls.VideoError(PART_ERROR)
            digest = hashlib.sha256()
            stage = 'file_sha256'
            with measure('sha256'), output.open('rb') as file:
                while await resource_slot.blocking('mp4_file_hash_batch', _digest_batch, file, digest, check=guard):
                    pass
            return width, height, digest.hexdigest(), media.duration
    except TimeoutError:
        if deadline.expired():
            log.warning('video_verify_timeout phase=%s limit_seconds=%s', stage, VERIFY_TIMEOUT)
        raise


def _digest_batch(file, digest):
    # Reuse the open file and hash state between bounded local sections.
    end = time.monotonic() + 1.5
    for _ in range(64):
        chunk = file.read(1024**2)
        if not chunk:
            return False
        count('sha256_bytes', len(chunk))
        digest.update(chunk)
        if time.monotonic() >= end:
            break
    return True


@timed('download')
async def _download(session, path, url, limit, *, fetch=None):
    with path.open('w+b') as file:
        return await (fetch or hls._fetch)(session, url, limit, target=file)


@timed('build')
async def build(session, index, cursor, root, output, ratio, lease, guard, progress, *, stop=None, phase=None, gate=None):
    """Choose the largest verified safe cut among a bounded, prefetched set."""
    transport = getattr(index, 'fetch', None)
    download = partial(_download, fetch=transport) if transport is not None else _download
    cap = hls.MAX_VIDEO_BYTES
    limit = len(index) if stop is None else stop
    start = index[cursor].start
    current_url = index[cursor].initialization
    map_file = root / 'initialization' if current_url else None
    size = 0
    members = []
    padding = {}
    cuts = []
    counts = [0, 0]
    first_media = previous = None
    near = 0
    init_size = 0
    ratio = ratio or (1.01 if current_url else .97)
    pos = cursor
    next_download = None
    pending_progress = []
    loop = asyncio.get_running_loop()
    batch_until = 0.
    try:
        async with asyncio.timeout(SOURCE_TIMEOUT) as deadline, AsyncExitStack() as source_batch:
            if map_file:
                if gate is not None:
                    await gate.before(MAX_INIT, deadline)
                init_size = await download(session, map_file, current_url, MAX_INIT)
            size = init_size
            while pos < limit:
                if gate is not None:
                    # The disk handoff may only credit files after the sole
                    # lookahead request has finished all of its writes.
                    if next_download is not None and gate.freeze and not gate.released.is_set():
                        await next_download
                    await gate.before(size, deadline)
                guard()
                seg = index[pos]
                if seg.flags & GAP:
                    break
                if members and seg.flags & DISCONTINUITY:
                    cuts.append((pos, size, tuple(counts)))
                    break
                if seg.initialization != current_url:
                    # A different URL can still carry the same initialization.
                    if map_file is None or seg.initialization is None:
                        cuts.append((pos, size, tuple(counts)))
                        break
                    other = root / 'other-map'
                    if gate is not None:
                        await gate.before(size + MAX_INIT, deadline)
                    await download(session, other, seg.initialization, MAX_INIT)
                    async with _media_phase('initialization_compare', guard):
                        same_map = await run_blocking(other.read_bytes) == await run_blocking(map_file.read_bytes)
                    if not same_map:
                        cuts.append((pos, size, tuple(counts)))
                        break
                    other.unlink()
                    current_url = seg.initialization
                path = root / f'segment-{pos}'
                if size + hls.MAX_SEGMENT_BYTES > WINDOW:
                    # The lookahead itself must fit inside the source window.
                    break
                if next_download is None:
                    if gate is not None:
                        await gate.before(size + hls.MAX_SEGMENT_BYTES, deadline)
                    media_bytes = await download(session, path, seg.url, hls.MAX_SEGMENT_BYTES)
                else:
                    media_bytes = await next_download
                    next_download = None

                # One socket and one lookahead segment. Reserve its maximum
                # allowed size before overlapping CDN I/O with the current probe.
                reserved = size + media_bytes + hls.MAX_SEGMENT_BYTES
                if ((gate is None or gate.allows(reserved))
                        and pos + 1 < limit and len(members) + 1 < MAX_PART_SEGMENTS
                        and reserved <= WINDOW
                        and (near < PREFETCH - 1 or (size + media_bytes) * ratio <= cap * .995)):
                    following = index[pos + 1]
                    if not following.flags & (GAP | DISCONTINUITY) and following.initialization == current_url:
                        next_path = root / f'segment-{pos + 1}'
                        next_download = asyncio.create_task(
                            download(session, next_path, following.url, hls.MAX_SEGMENT_BYTES))
                paths = (map_file, path) if map_file else (path,)
                if not pending_progress:
                    await source_batch.enter_async_context(_media_phase('source_probe_and_scan', guard))
                    batch_until = loop.time() + SOURCE_BATCH_SECONDS
                with measure('segment_probe'):
                    async with asyncio.timeout(40):
                        probe = await _probe(_format_args(map_file), paths, lease, guard)
                repair = None
                if map_file is None:
                    with measure('ts_tail_scan'):
                        repair = await run_blocking(_ts_padding, path)
                if not members:
                    if not probe.key:
                        raise hls.VideoError('Начало части не является независимой границей видеопотока.')
                    first_media = probe
                else:
                    if probe.key:
                        cuts.append((pos, size, tuple(counts)))
                    if probe.config != first_media.config:
                        if not probe.key:
                            raise hls.VideoError('Параметры дорожки изменились без независимой границы.')
                        break
                    if any(abs(last - begin) > .35 for (_, last), (begin, _) in zip(previous.ends, probe.ends)):
                        raise hls.VideoError('В дорожке Twitch обнаружен разрыв между сегментами.')
                if sum(counts) + sum(probe.counts) > PACKETS or len(members) >= MAX_PART_SEGMENTS:
                    break
                members.append(path)
                if repair:
                    padding[path] = repair
                size += media_bytes
                counts = [a+b for a, b in zip(counts, probe.counts)]
                previous = probe
                pos += 1
                if gate is not None and not gate.released.is_set():
                    count('pipeline_ahead_segments')
                    count('pipeline_ahead_bytes', media_bytes)
                if size * ratio > cap * .995:
                    near += 1
                pending_progress.append(pos)
                # Only consume the existing lookahead if its writes already
                # finished and before() cannot park. A new in-flight download
                # or Telegram progress never extends the local section.
                if (resource_slot.enabled() and next_download is not None and next_download.done()
                        and not next_download.cancelled() and next_download.exception() is None
                        and near < PREFETCH and loop.time() < batch_until
                        and (gate is None or gate.allows(size))):
                    continue
                await source_batch.aclose()
                for completed in pending_progress:
                    await progress(completed)
                pending_progress.clear()
                if near >= PREFETCH:
                    break
            if members and pos == limit:
                cuts.append((pos, size, tuple(counts)))
            if members and pos < limit and index[pos].flags & GAP:
                # Report the missing source on the next iteration, after any valid prefix.
                cuts.append((pos, size, tuple(counts)))
        for completed in pending_progress:
            await progress(completed)

    finally:
        if next_download is not None:
            async def retire_download():
                next_download.cancel()
                result, = await asyncio.gather(next_download, return_exceptions=True)
                next_path.unlink(missing_ok=True)
                if isinstance(result, hls.SourceAccessError):
                    raise result
            await finish(retire_download())

    if not cuts:
        if index[cursor].flags & GAP:
            raise hls.VideoError('В выбранном диапазоне Twitch отсутствует сегмент.')
        raise hls.VideoError('Не найдена независимая граница в пределах бюджета части.')

    chosen = max((i for i, (_, raw, _) in enumerate(cuts) if raw * ratio <= cap * .995), default=0)

    async def candidate(i):
        end, raw, packets = cuts[i]
        paths = members[:end-cursor]
        count('mux_candidates')
        async with _media_phase('mp4_mux', guard):
            await _mux(([map_file] if map_file else []) + paths, map_file, output, lease, guard,
                       padding={path: padding[path] for path in paths if path in padding})
        return output.stat().st_size

    if gate is not None:
        await gate.before(None)  # Never reserve an MP4 before the previous send settles.
    if phase is not None:
        await phase('mux')
    actual = await candidate(chosen)
    if actual > cap:
        measured = actual / cuts[chosen][1]
        fallback = max((i for i in range(chosen) if cuts[i][1] * measured <= cap * .997), default=-1)
        if fallback < 0:
            raise hls.VideoError('Самостоятельная часть превышает предел размера MP4.')
        chosen = fallback
        actual = await candidate(chosen)
    else:
        measured = actual / cuts[chosen][1]
        extension = max((i for i in range(chosen+1, len(cuts))
                         if cuts[i][1] * measured * 1.001 <= cap * .9995), default=chosen)
        if extension != chosen:
            expanded = await candidate(extension)
            if expanded <= cap:
                chosen, actual = extension, expanded
            else:
                actual = await candidate(chosen)
    if not 0 < actual <= cap:
        raise hls.VideoError('Самостоятельная часть превышает предел размера MP4.')
    end, raw, packets = cuts[chosen]
    stop = index[end-1].end
    paths = members[:end-cursor]
    repairs = {path: padding[path] for path in paths if path in padding}
    if phase is not None:
        await phase('verify')
    width, height, digest, duration = await _verify(
        output, packets, (stop-start)/SECOND, lease, guard, paths=paths, padding=repairs)
    return Part(end, Decimal(start)/SECOND, Decimal(stop)/SECOND, width, height, actual, actual/raw, digest, duration)
