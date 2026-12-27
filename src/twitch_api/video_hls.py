"""Restricted, anonymous Twitch VOD playlist selection for the MP4 worker."""
import asyncio
from dataclasses import dataclass
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit

import aiohttp

from src.config import GQL_ENDPOINT, get_twitch_gql_client_id
from src.database.db_results import normalize_vod_id
from src.workers.worker_io import run_blocking
from src.video_timing import measure

MAX_SEGMENT_BYTES = 24 * 1024**2
MAX_VIDEO_BYTES = 1968 * 1024**2
MAX_PLAYLIST_BYTES = 2 * 1024**2
_QUERY = """query FragmentPlayback($id: ID!) {
  video(id:$id) { broadcastType status lengthSeconds }
  videoPlaybackAccessToken(id:$id,params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"}) {
    value signature
  }
}"""
_ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_TEMPORARY = {408, 429, 500, 502, 503, 504}
_CDN_ACCESS = {401, 403, 404, 410}


class VideoError(Exception):
    pass


class CDNAccessError(VideoError):
    """A CDN refusal that may be caused by stale playback URLs."""

    def __init__(self):
        super().__init__('Twitch больше не отдаёт часть дорожки по текущим адресам.')


class SourceAccessError(VideoError):
    """A terminal refusal from an independent source; do not refresh or retry it."""


@dataclass(frozen=True)
class Quality:
    label: str
    bandwidth: int
    url: str
    fps: float = 60

    def estimate(self, seconds):
        return int(self.bandwidth * seconds / 8)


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


async def _fetch(session, url, max_bytes, *, payload=None, headers=None, target=None, provider='Twitch'):
    for attempt in range(3):
        try:
            request = session.request('POST' if payload else 'GET', url, json=payload,
                                      headers=headers, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=25))
            async with request as response:
                if provider != 'Twitch' and response.status == 429:
                    raise SourceAccessError(f'{provider} ограничил частоту запросов. Попробуйте позже.')
                if response.status in _TEMPORARY:
                    raise OSError()
                if not payload and response.status in _CDN_ACCESS:
                    if provider == 'Twitch':
                        raise CDNAccessError()
                    raise SourceAccessError(f'{provider} не предоставил доступ к запрошенному объекту.')
                if response.status != 200:
                    if provider != 'Twitch':
                        raise SourceAccessError(f'{provider} не предоставил запрошенные данные.')
                    raise VideoError('Twitch не предоставил плейлист или сегмент видео.')
                if response.content_length is not None and response.content_length > max_bytes:
                    raise VideoError('Данные дорожки превысили допустимый размер.')
                data = bytearray()
                size = 0
                if target is not None:
                    await run_blocking(target.seek, 0)
                    await run_blocking(target.truncate)
                async for chunk in response.content.iter_chunked(128 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise VideoError('Данные дорожки превысили допустимый размер.')
                    if target is None:
                        data.extend(chunk)
                    else:
                        with measure('download_disk_write'):
                            await run_blocking(target.write, chunk)
                if not size:
                    raise OSError()
                return data if target is None else size
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            if attempt == 2:
                raise VideoError(f'Не удалось полностью получить данные {provider}.') from None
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
        fps_tag = tags.get('FRAME-RATE', '')
        fps = float(fps_tag) if re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]+)?', fps_tag) else 0
        label = f'{resolution[1]}p'
        if fps:
            label += f' · {round(fps)} fps'
        if tags.get('VIDEO') == 'chunked':
            label += ' · исходное'
        result.append(Quality(label, int(bandwidth), media_url(base, url), fps or 60))
    if not result or len(result) > 16:
        raise VideoError('Для этого VOD нет поддерживаемых дорожек MP4.')
    return result


async def qualities(session, vod_id, *, allow_live=False):
    vod_id = normalize_vod_id(vod_id)
    try:
        raw = await _fetch(session, GQL_ENDPOINT, 128 * 1024,
                           payload={'query': _QUERY, 'variables': {'id': vod_id}},
                           headers={'Client-ID': get_twitch_gql_client_id(), 'User-Agent': 'Mozilla/5.0'})
        data = json.loads(raw)['data']
        video, token = data['video'], data['videoPlaybackAccessToken']
        auth = json.loads(token['value'])
        statuses = ('RECORDED', 'RECORDING') if allow_live else ('RECORDED',)
        if (video['broadcastType'] != 'ARCHIVE' or video['status'] not in statuses
                or auth['authorization']['forbidden'] is not False
                or auth.get('chansub', {}).get('restricted_bitrates')
                or type(video['lengthSeconds']) is not int or video['lengthSeconds'] < 0
                or video['lengthSeconds'] == 0 and video['status'] == 'RECORDED'):
            raise ValueError()
        url = f'https://usher.ttvnw.net/vod/{vod_id}.m3u8?' + urlencode({
            'sig': token['signature'], 'token': token['value'], 'allow_source': 'true',
            'player': 'twitchweb', 'playlist_include_framerate': 'true',
        })
    except (ValueError, KeyError, TypeError, AttributeError):
        message = 'Скачивание доступно только для публичных записей Twitch.' if allow_live else 'Доступны только завершённые публичные VOD.'
        raise VideoError(message) from None
    result = video['lengthSeconds'], master_qualities(url, await _fetch(session, url, MAX_PLAYLIST_BYTES))
    return (*result, video['status'] == 'RECORDING') if allow_live else result
