"""Acquire, plan and verify one MP4 part at a time."""
import asyncio
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import hashlib
import logging
import os

from src.twitch_api import video_hls as hls
from src.video_range_index import DISCONTINUITY, GAP, SECOND
from src.workers.worker_io import run_blocking
from src.video_timing import count, measure, timed

PACKETS = 200_000
WINDOW = 2560 * 1024**2
MAX_INIT = 4 * 1024**2
MAX_PART_SEGMENTS = 1800
VERIFY_TIMEOUT = 360
MUX_TIMEOUT = 480
SOURCE_TIMEOUT = 2400
PREFETCH = 3
FINGERPRINT_GROUP = 12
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


class MediaFingerprintError(hls.VideoError):
    pass


async def _discard(stream):
    while await stream.read(IO_SIZE):
        pass


async def _terminate(process):
    # An early packet-limit rejection leaves unread stdout. Drain it while
    # waiting for exit so a paused pipe neither blocks wait() nor outlives the loop.
    drain = asyncio.create_task(_discard(process.stdout)) if process.stdout is not None else None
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
        if drain is not None:
            await drain
    finally:
        if drain is not None and not drain.done():
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)


async def _spawn(*args, lease=None, **kwargs):
    count(args[0] + '_starts')
    env = {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'WINDIR') if key in os.environ}
    if lease is not None and os.name == 'posix':
        kwargs['pass_fds'] = (lease,)
    task = asyncio.create_task(asyncio.create_subprocess_exec(*args, env=env, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        process = await task
        await _terminate(process)
        raise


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
        if feed and not feed.done():
            feed.cancel()
        await _terminate(proc)
        if feed:
            await asyncio.gather(feed, return_exceptions=True)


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
        if not feed.done():
            feed.cancel()
        await _terminate(proc)
        await asyncio.gather(feed, diagnostic, exited, return_exceptions=True)


async def _hash_media(input_args, paths, padding, fingerprints, lease, guard, *, cwd=None):
    # Filter only the proof stream. The actual MP4 retains its unfiltered media.
    proc = await _spawn(
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', *input_args,
        '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
        '-bsf:v', 'h264_mp4toannexb,filter_units=pass_types=1-5',
        '-bsf:a', 'aac_adtstoasc', '-f', 'framehash', 'pipe:1',
        lease=lease, cwd=cwd, stdin=asyncio.subprocess.PIPE if paths else asyncio.subprocess.DEVNULL,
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
        if cwd is None:
            log.warning('video_mp4_rejected reason=media_fingerprint_probe')
        raise MediaFingerprintError(PART_ERROR) from None
    finally:
        if feed and not feed.done():
            feed.cancel()
        await _terminate(proc)
        if feed:
            await asyncio.gather(feed, return_exceptions=True)


def _write_proof_manifest(manifest, paths, durations, padding):
    entries = ['ffconcat version 1.0\n']
    size = 0
    for path, duration in zip(paths, durations, strict=True):
        # Only our private, numbered spool files can become nested inputs.
        name = path.name
        suffix = name.removeprefix('segment-')
        if path.parent != manifest.parent or name == suffix or not (suffix.isascii() and suffix.isdecimal()):
            raise MediaFingerprintError(PART_ERROR)
        if path in padding:
            end = padding[path][0]
            url = f'subfile,,start,0,end,{end},,:{name}'
            size += end
        else:
            url = name
            size += path.stat().st_size
        entries.append(f"file '{url}'\nduration {Decimal(duration) / SECOND}\n")
    manifest.write_text(''.join(entries), encoding='ascii')
    return size


async def _grouped_fingerprints(paths, durations, padding, lease, guard):
    fingerprints = [hashlib.sha256(), hashlib.sha256()]
    manifest = paths[0].with_name('proof.ffconcat')
    for start in range(0, len(paths), FINGERPRINT_GROUP):
        stop = start + FINGERPRINT_GROUP
        try:
            count('fingerprint_group_source_bytes', await run_blocking(
                _write_proof_manifest, manifest, paths[start:stop], durations[start:stop], padding))
            # concat opens each source as a separate demuxer. subfile excludes
            # only the already-verified empty tail, with no copy or TS rewrite.
            await _hash_media(
                ['-protocol_whitelist', 'file,subfile', '-f', 'concat', '-safe', '0',
                 '-auto_convert', '0', '-i', manifest.name], (), None, fingerprints, lease, guard,
                cwd=manifest.parent)
        finally:
            await run_blocking(manifest.unlink, missing_ok=True)
    return tuple(h.digest() for h in fingerprints)


@timed('fingerprint')
async def _check_media(output, paths, padding, lease, guard, *, durations=()):
    result = [hashlib.sha256(), hashlib.sha256()]
    await _hash_media(['-i', str(output)], (), None, result, lease, guard)
    expected = tuple(h.digest() for h in result)
    if len(paths) > 1 and durations:
        try:
            if await _grouped_fingerprints(paths, durations, padding, lease, guard) == expected:
                return
        except MediaFingerprintError:
            pass
        # The independent reference also handles layouts/timestamps that the
        # concat demuxer cannot represent without changing packet boundaries.
        count('fingerprint_group_fallbacks')
    source = [hashlib.sha256(), hashlib.sha256()]
    for path in paths:
        await _hash_media(_format_args(None), [path], padding, source, lease, guard)
    if tuple(h.digest() for h in source) != expected:
        log.warning('video_mp4_rejected reason=media_fingerprint_mismatch')
        raise hls.VideoError(PART_ERROR)

async def _verify(output, expected, duration, lease, guard, *, paths=(), padding=None, durations=()):
    async with asyncio.timeout(VERIFY_TIMEOUT):
        with measure('mp4_probe'):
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
            await _check_media(output, paths, padding, lease, guard, durations=durations)
        # Check the independent start and that the faststart sample tables support seeking.
        with measure('decode_checks'):
            for point in (0, duration / 2):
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
                    await _terminate(proc)
        width, height = map(int, media.config[1:3])
        if min(width, height) <= 0:
            log.warning('video_mp4_rejected reason=invalid_dimensions')
            raise hls.VideoError(PART_ERROR)
        digest = hashlib.sha256()
        with measure('sha256'), output.open('rb') as file:
            while chunk := await run_blocking(file.read, 1024**2):
                count('sha256_bytes', len(chunk))
                digest.update(chunk)
        return width, height, digest.hexdigest(), media.duration


@timed('download')
async def _download(session, path, url, limit):
    with path.open('w+b') as file:
        return await hls._fetch(session, url, limit, target=file)


@timed('build')
async def build(session, index, cursor, root, output, ratio, lease, guard, progress, *, stop=None, phase=None):
    """Choose the largest verified safe cut among a bounded, prefetched set."""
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
    try:
        async with asyncio.timeout(SOURCE_TIMEOUT):
            if map_file:
                init_size = await _download(session, map_file, current_url, MAX_INIT)
            size = init_size
            while pos < limit:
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
                    await _download(session, other, seg.initialization, MAX_INIT)
                    if await run_blocking(other.read_bytes) != await run_blocking(map_file.read_bytes):
                        cuts.append((pos, size, tuple(counts)))
                        break
                    other.unlink()
                    current_url = seg.initialization
                path = root / f'segment-{pos}'
                if size + hls.MAX_SEGMENT_BYTES > WINDOW:
                    # The lookahead itself must fit inside the source window.
                    break
                if next_download is None:
                    media_bytes = await _download(session, path, seg.url, hls.MAX_SEGMENT_BYTES)
                else:
                    media_bytes = await next_download
                    next_download = None

                # One socket and one lookahead segment. Reserve its maximum
                # allowed size before overlapping CDN I/O with the current probe.
                if (pos + 1 < limit and len(members) + 1 < MAX_PART_SEGMENTS
                        and size + media_bytes + hls.MAX_SEGMENT_BYTES <= WINDOW
                        and (near < PREFETCH - 1 or (size + media_bytes) * ratio <= cap * .995)):
                    following = index[pos + 1]
                    if not following.flags & (GAP | DISCONTINUITY) and following.initialization == current_url:
                        next_path = root / f'segment-{pos + 1}'
                        next_download = asyncio.create_task(
                            _download(session, next_path, following.url, hls.MAX_SEGMENT_BYTES))
                paths = (map_file, path) if map_file else (path,)
                with measure('segment_probe'):
                    async with asyncio.timeout(40):
                        probe = await _probe(_format_args(map_file), paths, lease, guard)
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
                if map_file is None:
                    with measure('ts_tail_scan'):
                        repair = await run_blocking(_ts_padding, path)
                    if repair:
                        padding[path] = repair
                size += media_bytes
                counts = [a+b for a, b in zip(counts, probe.counts)]
                previous = probe
                pos += 1
                await progress(pos)
                if size * ratio > cap * .995:
                    near += 1
                    if near >= PREFETCH:
                        break
            if members and pos == limit:
                cuts.append((pos, size, tuple(counts)))
            if members and pos < limit and index[pos].flags & GAP:
                # Report the missing source on the next iteration, after any valid prefix.
                cuts.append((pos, size, tuple(counts)))

    finally:
        if next_download is not None:
            next_download.cancel()
            await asyncio.gather(next_download, return_exceptions=True)
            next_path.unlink(missing_ok=True)

    if not cuts:
        if index[cursor].flags & GAP:
            raise hls.VideoError('В выбранном диапазоне Twitch отсутствует сегмент.')
        raise hls.VideoError('Не найдена независимая граница в пределах бюджета части.')

    chosen = max((i for i, (_, raw, _) in enumerate(cuts) if raw * ratio <= cap * .995), default=0)

    async def candidate(i):
        end, raw, packets = cuts[i]
        paths = members[:end-cursor]
        count('mux_candidates')
        await _mux(([map_file] if map_file else []) + paths, map_file, output, lease, guard,
                   padding={path: padding[path] for path in paths if path in padding})
        return output.stat().st_size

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
    durations = tuple(index[pos].end - index[pos].start for pos in range(cursor, end)) if repairs else ()
    if phase is not None:
        await phase('verify')
    width, height, digest, duration = await _verify(
        output, packets, (stop-start)/SECOND, lease, guard, paths=paths, padding=repairs, durations=durations)
    return Part(end, Decimal(start)/SECOND, Decimal(stop)/SECOND, width, height, actual, actual/raw, digest, duration)
