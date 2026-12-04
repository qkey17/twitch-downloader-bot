"""Restricted, anonymous Twitch VOD playlist selection for the MP4 worker."""
import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit

import aiohttp

from src.config import GQL_ENDPOINT, get_twitch_gql_client_id
from src.database.db_results import normalize_vod_id

MAX_INTERVAL = 600
MAX_SEGMENT_BYTES = 24 * 1024**2
MAX_VIDEO_BYTES = 500 * 1024**2
MAX_PLAYLIST_BYTES = 2 * 1024**2
_QUERY = """query FragmentPlayback($id: ID!) {
  video(id:$id) { broadcastType status lengthSeconds }
  videoPlaybackAccessToken(id:$id,params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"}) {
    value signature
  }
}"""
_ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_TEMPORARY = {408, 429, 500, 502, 503, 504}


class VideoError(Exception):
    pass


@dataclass(frozen=True)
class Quality:
    label: str
    bandwidth: int
    url: str

    def estimate(self, seconds):
        return int(self.bandwidth * seconds / 8)


@dataclass(frozen=True)
class Clip:
    start: Decimal
    end: Decimal
    segments: tuple[str, ...]
    initialization: str | None = None


def clock(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    minutes, whole = divmod(remainder, 60)
    fraction = format(seconds % 1, 'f')[1:].rstrip('0') if seconds % 1 else ''
    return f'{hours:02}:{minutes:02}:{whole:02}{fraction}'


def media_url(base, value):
    # Playback supplies CDN paths. Never hand arbitrary URLs, redirects or
    # FFmpeg protocols to the muxer, and never forward auth/cookies to the CDN.
    try:
        if not value or re.search(r'[\x00-\x20\x7f\\]', value):
            raise ValueError()
        url = urljoin(base, value)
        p = urlsplit(url)
        if p.scheme != 'https' or p.username is not None or p.password is not None or p.port is not None or p.fragment:
            raise ValueError()
        if not p.hostname or not p.hostname.endswith(('.ttvnw.net', '.twitchcdn.net', '.cloudfront.net')):
            raise ValueError()
        return url
    except ValueError:
        raise VideoError('Twitch вернул неподдерживаемый адрес видео.') from None


async def _fetch(session, url, max_bytes, *, payload=None, headers=None):
    for attempt in range(3):
        try:
            request = session.request('POST' if payload else 'GET', url, json=payload,
                                      headers=headers, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=25))
            async with request as response:
                if response.status in _TEMPORARY:
                    raise OSError()
                if response.status != 200:
                    raise VideoError('Twitch не предоставил плейлист или сегмент видео.')
                if response.content_length is not None and response.content_length > max_bytes:
                    raise VideoError('Данные дорожки превысили допустимый размер.')
                data = bytearray()
                async for chunk in response.content.iter_chunked(128 * 1024):
                    if len(data) + len(chunk) > max_bytes:
                        raise VideoError('Данные дорожки превысили допустимый размер.')
                    data.extend(chunk)
                if not data:
                    raise OSError()
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            if attempt == 2:
                raise VideoError('Не удалось полностью получить данные Twitch.') from None
            await asyncio.sleep(1 + attempt)


def _lines(data):
    try:
        lines = data.decode('utf-8-sig').splitlines()
    except UnicodeError:
        raise VideoError('Плейлист Twitch недоступен.') from None
    if not lines or lines[0] != '#EXTM3U':
        raise VideoError('Плейлист Twitch недоступен.')
    return [line.strip() for line in lines if line.strip()]


def master_qualities(base, data):
    lines = _lines(data)
    result = []
    for line, url in zip(lines, lines[1:]):
        if not line.startswith('#EXT-X-STREAM-INF:') or url.startswith('#'):
            continue
        tags = {key: value.strip('"') for key, value in _ATTR.findall(line.split(':', 1)[1])}
        codecs = tags.get('CODECS', '').split(',')
        resolution = re.fullmatch(r'[0-9]{2,4}x([0-9]{2,4})', tags.get('RESOLUTION', ''))
        bandwidth = tags.get('AVERAGE-BANDWIDTH') or tags.get('BANDWIDTH', '')
        if (not resolution or not re.fullmatch(r'[1-9][0-9]{0,8}', bandwidth)
                or not any(x.startswith('avc1.') for x in codecs) or not any(x.startswith('mp4a.') for x in codecs)
                or 'AUDIO' in tags):
            continue
        fps = tags.get('FRAME-RATE', '')
        label = f'{resolution[1]}p'
        if re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]+)?', fps):
            label += f' · {round(float(fps))} fps'
        if tags.get('VIDEO') == 'chunked':
            label += ' · исходное'
        result.append(Quality(label, int(bandwidth), media_url(base, url)))
    if not result or len(result) > 16:
        raise VideoError('Для этого VOD нет поддерживаемых дорожек MP4.')
    return result


async def qualities(session, vod_id):
    vod_id = normalize_vod_id(vod_id)
    try:
        raw = await _fetch(session, GQL_ENDPOINT, 128 * 1024,
                           payload={'query': _QUERY, 'variables': {'id': vod_id}},
                           headers={'Client-ID': get_twitch_gql_client_id(), 'User-Agent': 'Mozilla/5.0'})
        data = json.loads(raw)['data']
        video, token = data['video'], data['videoPlaybackAccessToken']
        auth = json.loads(token['value'])
        if (video['broadcastType'] != 'ARCHIVE' or video['status'] != 'RECORDED'
                or auth['authorization']['forbidden'] is not False
                or auth.get('chansub', {}).get('restricted_bitrates')
                or type(video['lengthSeconds']) is not int or video['lengthSeconds'] <= 0):
            raise ValueError()
        url = f'https://usher.ttvnw.net/vod/{vod_id}.m3u8?' + urlencode({
            'sig': token['signature'], 'token': token['value'], 'allow_source': 'true',
            'player': 'twitchweb', 'playlist_include_framerate': 'true',
        })
    except (ValueError, KeyError, TypeError, AttributeError):
        raise VideoError('Доступны только завершённые публичные VOD.') from None
    return video['lengthSeconds'], master_qualities(url, await _fetch(session, url, MAX_PLAYLIST_BYTES))


def select_clip(base, data, start, end):
    lines = _lines(data)
    if '#EXT-X-ENDLIST' not in lines or not 0 <= start < end <= start + MAX_INTERVAL:
        raise VideoError('Дорожка ещё не завершена или интервал недопустим.')
    position = Decimal(0)
    duration = None
    selected = []
    first = last = None
    gap = discontinuity = False
    initialization = None
    pending_map = active_map = None
    try:
        for line in lines[1:]:
            if line.startswith('#EXTINF:'):
                if duration is not None:
                    raise ValueError()
                value = line[8:].split(',', 1)[0]
                if not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,9})?', value):
                    raise ValueError()
                duration = Decimal(value)
                if not 0 < duration <= 60:
                    raise ValueError()
            elif line in ('#EXT-X-GAP', '#EXT-X-DISCONTINUITY'):
                gap |= line == '#EXT-X-GAP'
                discontinuity |= line == '#EXT-X-DISCONTINUITY'
            elif line.startswith('#EXT-X-MAP:'):
                # A map applies until superseded. Only maps referenced by
                # selected media are eligible for validation and fetching.
                pending_map = line
            elif line.startswith(('#EXT-X-KEY:', '#EXT-X-BYTERANGE:')):
                raise VideoError('Дорожка Twitch использует шифрование или диапазоны байтов.')
            elif not line.startswith('#'):
                if duration is None:
                    raise ValueError()
                edge = position + duration
                if position < end and edge > start:
                    if gap:
                        raise VideoError('В выбранном интервале Twitch отсутствует сегмент видео.')
                    if discontinuity and selected:
                        raise VideoError('В выбранном интервале есть разрыв дорожки Twitch.')
                    if pending_map is not None:
                        match = re.fullmatch(r'#EXT-X-MAP:URI="([^"]+)"', pending_map)
                        if not match:
                            raise VideoError('Дорожка Twitch использует неподдерживаемую карту инициализации MP4.')
                        active_map = media_url(base, match[1])
                        if not urlsplit(active_map).path.endswith('.mp4'):
                            raise VideoError('Дорожка Twitch использует неподдерживаемую карту инициализации MP4.')
                        pending_map = None
                    if selected and initialization != active_map:
                        raise VideoError('В выбранном интервале меняется карта инициализации MP4.')
                    extension = ('.mp4', '.m4s') if active_map else ('.ts',)
                    if not urlsplit(line).path.endswith(extension):
                        raise VideoError('Формат сегментов выбранной дорожки Twitch не поддерживается.')
                    if first is None:
                        first = position
                        initialization = active_map
                    selected.append(media_url(base, line))
                    last = edge
                position, duration, gap, discontinuity = edge, None, False, False
        if not selected or end > position or duration is not None or len(selected) > 1200:
            raise ValueError()
    except (ValueError, InvalidOperation):
        raise VideoError('Выбранный интервал нельзя собрать из доступных сегментов.') from None
    return Clip(first, last, tuple(selected), initialization)


async def get_clip(session, quality, start, end):
    data = await _fetch(session, quality.url, MAX_PLAYLIST_BYTES)
    return select_clip(quality.url, data, start, end)


async def get_segment(session, url):
    return await _fetch(session, url, MAX_SEGMENT_BYTES)
