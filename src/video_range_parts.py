"""Acquire, plan and verify one MP4 part at a time."""
import asyncio
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import logging
import os

from src.twitch_api import video_hls as hls
from src.video_range_index import DISCONTINUITY, GAP, SECOND

PACKETS = 200_000
WINDOW = 2560 * 1024**2
MAX_INIT = 4 * 1024**2
MAX_PART_SEGMENTS = 1800
VERIFY_TIMEOUT = 360
MUX_TIMEOUT = 480
SOURCE_TIMEOUT = 2400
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


async def _feed(pipe, paths):
    try:
        for path in paths:
            with path.open('rb') as file:
                while data := file.read(IO_SIZE):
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


async def _mux(paths, initialization, output, lease, guard):
    proc = await _spawn(
        'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-xerror',
        *_format_args(initialization), '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
        '-movflags', '+faststart', '-fs', str(hls.MAX_VIDEO_BYTES + DISK_EXCESS // 2), '-y', str(output),
        lease=lease, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE)
    feed = asyncio.create_task(_feed(proc.stdin, paths))
    diagnostic = asyncio.create_task(_mux_diagnostic(proc.stderr))
    try:
        async with asyncio.timeout(MUX_TIMEOUT):
            while proc.returncode is None:
                guard(proc.pid)
                if output.exists() and output.stat().st_size > hls.MAX_VIDEO_BYTES + DISK_EXCESS:
                    raise hls.VideoError('Кандидат MP4 превысил рабочий бюджет.')
                await asyncio.sleep(.25)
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
        await asyncio.gather(feed, diagnostic, return_exceptions=True)


async def _verify(output, expected, duration, lease, guard):
    async with asyncio.timeout(VERIFY_TIMEOUT):
        media = await _probe(['-i', str(output)], (), lease, guard)
        if not media.key or media.counts != expected or abs(media.duration - duration) > 2:
            log.warning('video_mp4_rejected keyframe=%s packets_match=%s duration_delta=%.3f',
                        media.key, media.counts == expected, media.duration - duration)
            raise hls.VideoError(PART_ERROR)
        # Check the independent start and that the faststart sample tables support seeking.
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
        with output.open('rb') as file:
            while chunk := file.read(1024**2):
                digest.update(chunk)
                await asyncio.sleep(0)
        return width, height, digest.hexdigest()


async def _download(session, path, url, limit):
    with path.open('w+b') as file:
        return await hls._fetch(session, url, limit, target=file)


async def build(session, index, cursor, root, output, ratio, lease, guard, progress, *, stop=None):
    """Choose the largest verified safe cut among a bounded, prefetched set."""
    cap = hls.MAX_VIDEO_BYTES
    limit = len(index) if stop is None else stop
    start = index[cursor].start
    current_url = index[cursor].initialization
    map_file = root / 'initialization' if current_url else None
    size = 0
    members = []
    cuts = []
    counts = [0, 0]
    first_media = previous = None
    near = 0
    init_size = 0
    ratio = ratio or (1.01 if current_url else .97)
    pos = cursor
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
                if other.read_bytes() != map_file.read_bytes():
                    cuts.append((pos, size, tuple(counts)))
                    break
                other.unlink()
                current_url = seg.initialization
            path = root / f'segment-{pos}'
            if size + hls.MAX_SEGMENT_BYTES > WINDOW:
                # The lookahead itself must fit inside the source window.
                break
            media_bytes = await _download(session, path, seg.url, hls.MAX_SEGMENT_BYTES)
            paths = (map_file, path) if map_file else (path,)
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

    if not cuts:
        if index[cursor].flags & GAP:
            raise hls.VideoError('В выбранном диапазоне Twitch отсутствует сегмент.')
        raise hls.VideoError('Не найдена независимая граница в пределах бюджета части.')

    chosen = max((i for i, (_, raw, _) in enumerate(cuts) if raw * ratio <= cap * .995), default=0)

    async def candidate(i):
        end, raw, packets = cuts[i]
        paths = members[:end-cursor]
        await _mux(([map_file] if map_file else []) + paths, map_file, output, lease, guard)
        return output.stat().st_size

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
    width, height, digest = await _verify(output, packets, (stop-start)/SECOND, lease, guard)
    return Part(end, Decimal(start)/SECOND, Decimal(stop)/SECOND, width, height, actual, actual/raw, digest)
