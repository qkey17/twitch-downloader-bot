"""Opt-in Premium video source with an identity separate from Twitch VOD IDs."""
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import partial
from io import BytesIO
import hashlib
import json
import os
import re

from src import admin_access, resource_slot, video_range_index as timeline
from src.twitch_api import video_hls as hls

API = 'https://api.vodvod.top'
CDN = 'dgeft87wbj63p.cloudfront.net'
MAX_CATALOG = 2 * 1024**2
MAX_RECORDS = 1000
MAX_PLAYLIST = hls.MAX_PLAYLIST_BYTES
LOGIN = re.compile(r'[a-z0-9_]{1,25}')
ID = re.compile(r'[1-9][0-9]{0,19}')
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
SHA256 = re.compile(r'[0-9a-f]{64}')
START = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
EXTINF = re.compile(r'#EXTINF:([0-9]{1,2}(?:\.[0-9]{1,9})?),')
QUALITY_LABEL = 'Исходная · параметры неизвестны'
UNAVAILABLE = 'Запись недоступна.'
INVALID_CATALOG = 'Сервис вернул неподтверждённый каталог записей.'
INVALID_PLAYLIST = 'Сервис вернул неполный или неподдерживаемый плейлист.'
CHANGED = 'Запись или плейлист изменились. Продолжение небезопасно.'


def configured():
    return os.getenv('TCD_VODVOD_ENABLED', '').strip().lower() == 'true'


def enabled(owner):
    return configured() and admin_access.role(owner) in ('owner', 'delegate')


def require_enabled(owner, *, accepted=None):
    # The active worker supplies a check scoped to its admitted operation.
    # Every new request requires current Premium rights.
    allowed = enabled(owner) if accepted is None else configured() and accepted()
    if not allowed:
        raise hls.VideoError(UNAVAILABLE)


def login(value):
    value = value.lower() if isinstance(value, str) else ''
    if not LOGIN.fullmatch(value):
        raise hls.VideoError('Укажите Twitch login канала.')
    return value


@dataclass(frozen=True)
class Identity:
    uuid: str
    broadcaster_id: str
    stream_id: str
    login: str
    start: str
    duration_ms: int

    def __post_init__(self):
        if (not isinstance(self.uuid, str) or not UUID.fullmatch(self.uuid)
                or any(not isinstance(v, str) or not ID.fullmatch(v)
                       for v in (self.broadcaster_id, self.stream_id))
                or not isinstance(self.login, str) or not LOGIN.fullmatch(self.login)
                or not isinstance(self.start, str) or not START.fullmatch(self.start)
                or type(self.duration_ms) is not int
                or not 1000 <= self.duration_ms <= timeline.MAX_ROWS * 60_000):
            raise ValueError('invalid source identity')
        if self.epoch <= 0:
            raise ValueError('invalid start')

    @property
    def epoch(self):
        return int(datetime.fromisoformat(self.start.replace('Z', '+00:00')).timestamp())

    @property
    def duration(self):
        return self.duration_ms // 1000


@dataclass(frozen=True)
class Record:
    identity: Identity
    title: str
    public: bool | None
    link: str


def playlist_url(identity, link):
    # An exact server-supplied relative Link; never construct a missing link.
    if link != f'/m3u8/{identity.stream_id}/{identity.epoch}/index.m3u8':
        raise hls.VideoError(INVALID_CATALOG)
    return API + link


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def catalog_records(data, channel):
    """Parse the observed Link/Metadata envelope; reject ambiguous identities."""
    try:
        rows = json.loads(data, object_pairs_hook=unique, parse_float=Decimal)
        if not isinstance(rows, list) or len(rows) > MAX_RECORDS:
            raise ValueError
        records, uuids, streams = [], set(), set()
        broadcaster = None
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('Metadata'), dict):
                raise ValueError
            meta = row['Metadata']
            uid, stream, creator = (meta[k] for k in ('ID', 'StreamID', 'StreamerID'))
            if (not isinstance(uid, str) or not UUID.fullmatch(uid)
                    or any(not isinstance(v, str) or not ID.fullmatch(v) for v in (stream, creator))
                    or meta.get('StreamerLoginAtStart', '').lower() != channel
                    or uid in uuids or stream in streams or broadcaster not in (None, creator)):
                raise ValueError
            uuids.add(uid)
            streams.add(stream)
            broadcaster = creator
            found, length = meta['BytesFound'], meta['HlsDurationSeconds']
            if not isinstance(found, dict) or not isinstance(length, dict):
                raise ValueError
            if found.get('Valid') is not True or found.get('Bool') is not True or length.get('Valid') is not True:
                continue
            if not row.get('Link'):
                continue
            seconds = length['Float64']
            if (type(seconds) not in (int, Decimal) or not Decimal(seconds).is_finite()
                    or not 1 <= seconds <= timeline.MAX_ROWS * 60):
                raise ValueError
            duration_ms = int((Decimal(seconds) * 1000).to_integral_value(rounding=ROUND_HALF_UP))
            identity = Identity(uid, creator, stream, channel, meta['StartTime'], duration_ms)
            playlist_url(identity, row['Link'])
            public = meta.get('Public')
            visibility = public.get('Bool') if isinstance(public, dict) and public.get('Valid') is True else None
            if visibility is not None and type(visibility) is not bool:
                raise ValueError
            title = meta.get('TitleAtStart') or 'Запись'
            if not isinstance(title, str):
                raise ValueError
            title = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in title).split())[:180]
            records.append(Record(identity, title or 'Запись', visibility, row['Link']))
        return sorted(records, key=lambda r: (r.identity.start, r.identity.uuid), reverse=True)
    except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation, OverflowError, RecursionError):
        raise hls.VideoError(INVALID_CATALOG) from None


async def metadata(session, channel):
    """Project public metadata only. Never return links to the list."""
    if not configured():
        return []
    channel = login(channel)
    raw = await hls._fetch(session, f'{API}/channels/@{channel}', MAX_CATALOG, provider='Сервис')
    if not configured():
        return []
    records = await resource_slot.blocking('vodvod_catalog', catalog_records, raw, channel, slot_timeout=.2)
    return [(r.identity, r.title) for r in records if r.public is False] if configured() else []


async def catalog(session, owner, channel, *, accepted=None):
    require_enabled(owner, accepted=accepted)
    channel = login(channel)
    raw = await hls._fetch(session, f'{API}/channels/@{channel}', MAX_CATALOG, provider='Сервис')
    require_enabled(owner, accepted=accepted)
    records = await resource_slot.blocking('vodvod_catalog', catalog_records, raw, channel, slot_timeout=.5)
    require_enabled(owner, accepted=accepted)
    return records


async def resolve(session, owner, identity, *, accepted=None):
    records = await catalog(session, owner, identity.login, accepted=accepted)
    match = [record for record in records if record.identity == identity]
    if len(match) != 1:
        raise hls.VideoError(CHANGED)
    return match[0]


def segment_url(identity, value, rank=None):
    # The observed distribution and path bind every TS to this exact stream.
    # Reject other origins, credentials, query strings, encoded traversal and
    # redirects even if they would pass the generic Twitch CDN predicate.
    try:
        if not isinstance(value, str) or len(value) > timeline.MAX_LINE:
            raise ValueError
        pattern = (rf'https://{re.escape(CDN)}/([0-9a-f]{{20}}_{re.escape(identity.login)}_'
                   rf'{identity.stream_id}_{identity.epoch}/chunked)/([0-9]+)(?:-muted)?\.ts')
        match = re.fullmatch(pattern, value)
        if match is None or rank is not None and match[2] != str(rank):
            raise ValueError
        return match[1]
    except (ValueError, OverflowError):
        raise hls.VideoError('Сервис вернул неподтверждённый адрес сегмента.') from None


def validate_playlist(data, identity):
    """Validate every URI and the complete recorded timeline before indexing."""
    try:
        if len(data) > MAX_PLAYLIST:
            raise ValueError
        lines = data.decode('utf-8-sig').splitlines()
        if not lines or lines[0] != '#EXTM3U':
            raise ValueError
        headers = {}
        expected = {'#EXT-X-VERSION': '3', '#EXT-X-PLAYLIST-TYPE': 'EVENT', '#EXT-X-MEDIA-SEQUENCE': '0'}
        pending = None
        first_date = None
        dated = False
        total = Decimal(0)
        rank = 0
        prefix = None
        final = False
        for line in lines[1:]:
            if not line:
                continue
            if final or len(line.encode()) > timeline.MAX_LINE or line.strip() != line:
                raise ValueError
            if line == '#EXT-X-ENDLIST':
                final = True
            elif line.startswith('#EXT-X-PROGRAM-DATE-TIME:'):
                if dated or pending is not None:
                    raise ValueError
                date = datetime.fromisoformat(line.split(':', 1)[1].replace('Z', '+00:00'))
                if date.tzinfo is None or date.utcoffset().total_seconds() != 0:
                    raise ValueError
                if rank == 0:
                    first_date = date
                dated = True
            elif (match := EXTINF.fullmatch(line)) is not None:
                if pending is not None:
                    raise ValueError
                pending = Decimal(match[1])
                if not 0 < pending <= 60:
                    raise ValueError
            elif line.startswith('#'):
                tag, _, value = line.partition(':')
                if (rank or pending is not None or tag in headers
                        or tag not in (*expected, '#EXT-X-TARGETDURATION', '#EXT-X-ALLOW-CACHE')):
                    raise ValueError
                headers[tag] = value
            else:
                if pending is None or rank >= timeline.MAX_ROWS:
                    raise ValueError
                directory = segment_url(identity, line, rank)
                if prefix is None:
                    prefix = directory
                    start = datetime.fromisoformat(identity.start.replace('Z', '+00:00'))
                    if first_date is None or not 0 <= (first_date - start).total_seconds() <= float(pending):
                        raise ValueError
                if prefix != directory:
                    raise ValueError
                total += pending
                rank += 1
                pending = None
                dated = False
        if (not final or pending is not None or dated or not rank
                or any(headers.get(k) != v for k, v in expected.items())
                or not re.fullmatch(r'[1-9][0-9]?', headers.get('#EXT-X-TARGETDURATION', ''))
                or abs(total * 1000 - identity.duration_ms) > Decimal('0.5')):
            raise ValueError
        return prefix
    except (ValueError, UnicodeError, TypeError, InvalidOperation, OverflowError):
        raise hls.VideoError(INVALID_PLAYLIST) from None


def source(identity, playlist_sha256):
    return {'kind': 'vodvod', 'record': asdict(identity), 'playlist_sha256': playlist_sha256}


def source_identity(value):
    if (not isinstance(value, dict) or set(value) != {'kind', 'record', 'playlist_sha256'}
            or value['kind'] != 'vodvod' or not isinstance(value['record'], dict)
            or not isinstance(value['playlist_sha256'], str) or not SHA256.fullmatch(value['playlist_sha256'])):
        raise ValueError('invalid source')
    return Identity(**value['record'])


async def fetch_playlist(session, owner, record, *, accepted=None):
    require_enabled(owner, accepted=accepted)
    url = playlist_url(record.identity, record.link)
    data = await hls._fetch(session, url, MAX_PLAYLIST, provider='Сервис')
    require_enabled(owner, accepted=accepted)
    return data


def quality():
    # No master rendition/bitrate is declared. The UI must not invent size.
    return hls.Quality(QUALITY_LABEL, 0, '', 0)


async def selection(session, owner, identity):
    record = await resolve(session, owner, identity)
    if record.public is not False:
        raise hls.VideoError(CHANGED)
    data = await fetch_playlist(session, owner, record)
    await resource_slot.blocking('vodvod_manifest_check', validate_playlist, data, identity, slot_timeout=.5)
    require_enabled(owner)
    return record, source(identity, hashlib.sha256(data).hexdigest()), quality()


PREVIEW_BYTES = 256 * 1024


def preview_url(data, identity):
    validate_playlist(data, identity)
    urls = [line for line in data.decode('utf-8-sig').splitlines() if line and not line.startswith('#')]
    index = len(urls) // 2
    segment_url(identity, urls[index], index)
    return urls[index]


async def preview_bytes(session, owner, identity):
    require_enabled(owner)
    record = await resolve(session, owner, identity)
    if record.public is not False:
        return None
    data = await fetch_playlist(session, owner, record)
    url = await resource_slot.blocking('preview_manifest', preview_url, data, identity, slot_timeout=.2)
    require_enabled(owner)
    async with session.get(url, allow_redirects=False, auto_decompress=False,
                           headers={'Range': f'bytes=0-{PREVIEW_BYTES - 1}', 'Accept-Encoding': 'identity'}) as response:
        match = re.fullmatch(rf'bytes 0-{PREVIEW_BYTES - 1}/([0-9]{{1,10}})', response.headers.get('Content-Range', ''))
        if (response.status != 206 or not match or not PREVIEW_BYTES <= int(match[1]) <= hls.MAX_SEGMENT_BYTES
                or response.content_length != PREVIEW_BYTES or response.headers.get('Content-Encoding')):
            return None
        require_enabled(owner)
        return await response.content.readexactly(PREVIEW_BYTES)


async def fetch_segment(owner, identity, prefix, session, url, limit, *, target, accepted=None):
    require_enabled(owner, accepted=accepted)
    if segment_url(identity, url) != prefix:
        raise hls.VideoError(INVALID_PLAYLIST)
    return await hls._fetch(session, url, limit, target=target, provider='Сервис')


def parse_selection(data, identity, expected, start, end, owner, *, accepted=None):
    prefix = validate_playlist(data, identity)
    if hashlib.sha256(data).hexdigest() != expected:
        raise hls.VideoError(CHANGED)
    try:
        with BytesIO(data) as file:
            index = timeline.parse(file, API, start, end, identity.duration)
    except hls.VideoError:
        raise hls.VideoError(INVALID_PLAYLIST) from None
    index.fetch = partial(fetch_segment, owner, identity, prefix, accepted=accepted)
    return index
