"""Bounded HLS index for one continuous selection (times are integer nanoseconds)."""
from array import array
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import re
import struct
import sys
from urllib.parse import urlsplit

from src.twitch_api import video_hls as hls

SECOND = 10**9
MAX_MANIFEST = 16 * 1024**2
MAX_ROWS = 60_000
MAX_INDEX = 24 * 1024**2
MAX_LINE = 8192
GAP, DISCONTINUITY = 1, 2
_COUNT = re.compile(r'[0-9]{1,10}')
_DURATION = re.compile(r'[0-9]{1,3}(?:\.[0-9]{1,9})?')
_MAP = re.compile(r'#EXT-X-MAP:URI="([^"]+)"')
_HEADER = struct.Struct('>QQQB')


@dataclass(frozen=True, slots=True)
class Segment:
    start: int
    end: int
    url: str
    initialization: str | None
    flags: int


class Index:
    def __init__(self):
        self.urls = bytearray()
        self.rows = array('Q')
        self.sequence = 0
        self.origin = 0
        self.digest = hashlib.sha256(b'tcd-video-range-v1')
        self.anchor = ''

    def __len__(self):
        return len(self.rows) // 6

    def __getitem__(self, pos):
        if not 0 <= pos < len(self):
            raise IndexError(pos)
        start, end, offset, length, map_offset, map_size = self.rows[pos*6:pos*6+6]
        return Segment(start, end, self.urls[offset:offset+length].decode(),
                       self.urls[map_offset:map_offset+map_size].decode() if map_size else None,
                       self.urls[offset-1])

    def put(self, value):
        encoded = value.encode()
        if len(encoded) > MAX_LINE:
            raise ValueError
        offset = len(self.urls)
        self.urls.extend(encoded)
        return offset, len(encoded)

    def add(self, start, end, url, init, map_path, flags):
        if len(self) >= MAX_ROWS:
            raise ValueError
        self.urls.append(flags)
        offset, length = self.put(url)
        self.rows.extend((start, end, offset, length, *init))
        if sys.getsizeof(self.rows) + sys.getsizeof(self.urls) > MAX_INDEX - 256 * 1024:
            raise ValueError
        path = urlsplit(url).path.encode()
        self.digest.update(_HEADER.pack(self.sequence, start, end, flags))
        for value in (path, map_path):
            self.digest.update(len(value).to_bytes(4, 'big'))
            self.digest.update(value)


def parse(file, base, start, end, vod_duration):
    index = Index()
    position = duration = 0
    rank = 0
    flags = 0
    pending_map = None
    init = (0, 0)
    map_path = b''
    final = False
    is_full = start == 0 and end == vod_duration
    begin, stop = start * SECOND, end * SECOND
    try:
        if file.readline(MAX_LINE + 1).decode('utf-8-sig').strip() != '#EXTM3U':
            raise ValueError
        while raw := file.readline(MAX_LINE + 1):
            if len(raw) > MAX_LINE:
                raise ValueError
            line = raw.decode().strip()
            if not line:
                continue
            if final:
                raise ValueError
            if line == '#EXT-X-ENDLIST':
                final = True
            elif line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
                value = line.split(':', 1)[1]
                if rank or not _COUNT.fullmatch(value):
                    raise ValueError
                index.sequence = int(value)
            elif line.startswith('#EXTINF:'):
                value = line[8:].split(',', 1)[0]
                if duration or not _DURATION.fullmatch(value):
                    raise ValueError
                duration = int(Decimal(value) * SECOND)
                if not 0 < duration <= 60 * SECOND:
                    raise ValueError
            elif line.startswith('#EXT-X-MAP:'):
                pending_map = line
            elif line == '#EXT-X-GAP':
                flags |= GAP
            elif line == '#EXT-X-DISCONTINUITY':
                flags |= DISCONTINUITY
            elif line.startswith(('#EXT-X-KEY:', '#EXT-X-BYTERANGE:', '#EXT-X-SKIP:')):
                raise hls.VideoError('Дорожка Twitch использует неподдерживаемое шифрование или диапазоны байтов.')
            elif not line.startswith('#'):
                if not duration or rank >= MAX_ROWS:
                    raise ValueError
                edge = position + duration
                if position < stop and edge > begin or is_full:
                    if not len(index):
                        index.origin = rank
                    if pending_map is not None:
                        match = _MAP.fullmatch(pending_map)
                        if not match:
                            raise ValueError
                        url = hls.media_url(base, match[1])
                        path = urlsplit(url).path
                        if not path.endswith('.mp4'):
                            raise ValueError
                        if not init[1] or url != map_url:
                            init = index.put(url)
                            map_path = path.encode()
                        map_url = url
                        pending_map = None
                    url = hls.media_url(base, line)
                    if not urlsplit(url).path.endswith(('.mp4', '.m4s') if init[1] else ('.ts',)):
                        raise ValueError
                    index.add(position, edge, url, init, map_path, flags)
                rank += 1
                position, duration, flags = edge, 0, 0
        tolerance = SECOND  # Twitch reports the total VOD duration in whole seconds.
        if (not final or duration or not len(index) or
                (is_full and abs(position - stop) > tolerance) or
                (not is_full and stop > position + tolerance)):
            raise ValueError
        index.digest.update(struct.pack('>QQ', index.origin, rank))
        index.anchor = index.digest.hexdigest()
        return index
    except (ValueError, OverflowError, UnicodeError):
        raise hls.VideoError('Плейлист Twitch неполный, несовместимый или превышает бюджет индекса.') from None
