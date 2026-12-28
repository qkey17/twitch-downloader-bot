"""Bounded, optional Twitch avatar composition; no persistent image store."""
import asyncio
from dataclasses import dataclass
import io
import warnings
import aiohttp
from PIL import Image, ImageDraw, ImageOps
from src import resource_slot
from .card_images import DEFAULT, avatar_url

BACKGROUND = (28, 30, 36)
SIZE = (720, 405)
DIAMETER = 240
MAX_INPUT = 2 * 1024 * 1024
MAX_PIXELS = 4 * 1024 * 1024
MAX_OUTPUT = 192 * 1024

@dataclass(frozen=True)
class ChannelImage:
    data: bytes


def compose(data):
    if len(data) > MAX_INPUT:raise ValueError('avatar_size')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=['PNG','JPEG','WEBP','GIF']) as image:
            if (max(image.size) > 2048 or image.width * image.height > MAX_PIXELS
                    or getattr(image,'is_animated',False)):raise ValueError('avatar_dimensions')
            image.load()
            face = ImageOps.fit(ImageOps.exif_transpose(image).convert('RGBA'), (DIAMETER*2,DIAMETER*2),
                                method=Image.Resampling.LANCZOS, centering=(.5,.5))
    # Render the 720x405 composition at 2x for exact half-pixel centering and soft edges.
    mask = Image.new('L',(DIAMETER*4,DIAMETER*4))
    ImageDraw.Draw(mask).ellipse((0,0,DIAMETER*4-1,DIAMETER*4-1),fill=255)
    mask = mask.resize((DIAMETER*2,DIAMETER*2),Image.Resampling.LANCZOS)
    from PIL import ImageChops
    mask = ImageChops.multiply(mask,face.getchannel('A'))
    canvas = Image.new('RGB',(SIZE[0]*2,SIZE[1]*2),BACKGROUND)
    # Symmetric center even on the odd 405-pixel final canvas.
    canvas.paste(face,(SIZE[0]-DIAMETER,SIZE[1]-DIAMETER),mask)
    canvas=canvas.resize(SIZE,Image.Resampling.LANCZOS)
    out=io.BytesIO();canvas.save(out,format='PNG',compress_level=6)
    if out.tell()>MAX_OUTPUT:raise ValueError('avatar_output')
    return ChannelImage(out.getvalue())


# One active request and at most two waiting requests, independent of URL.
MAX_PENDING = 3
QUEUE_TIMEOUT = 1.5
HTTP_TIMEOUT = 3.0
SLOT_TIMEOUT = 2.0
RETRY_DELAY = .25


class AvatarLoader:
    """Limit concurrent work without retaining URLs, images or failed results."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.pending = 0

    async def get(self, http, url):
        url = avatar_url(url)
        if not url or http is None or self.pending >= MAX_PENDING:
            return DEFAULT

        self.pending += 1
        try:
            try:
                async with asyncio.timeout(QUEUE_TIMEOUT):
                    await self.lock.acquire()
            except TimeoutError:
                return DEFAULT
            try:
                raw = await self._download(http, url)
                if raw is None:
                    return DEFAULT
                return await resource_slot.blocking(
                    'channel_avatar', compose, raw, slot_timeout=SLOT_TIMEOUT)
            except Exception:
                return DEFAULT  # Optional image; do not log identifying metadata.
            finally:
                self.lock.release()
        finally:
            self.pending -= 1

    async def _download(self, http, url):
        for attempt in range(2):
            delay = RETRY_DELAY
            try:
                async with http.get(
                    url, allow_redirects=False, auto_decompress=False,
                    timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT),
                    headers={'Cache-Control': 'no-cache, no-store'},
                ) as response:
                    if response.status == 200:
                        if response.headers.get('Content-Encoding', 'identity') != 'identity':
                            return None
                        if response.content_length is not None and response.content_length > MAX_INPUT:
                            return None
                        raw = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            if len(raw) + len(chunk) > MAX_INPUT:
                                return None
                            raw.extend(chunk)
                        return bytes(raw)
                    if response.status not in (408, 429) and not 500 <= response.status < 600:
                        return None
                    retry_after = response.headers.get('Retry-After')
                    if retry_after is not None:
                        # Honor a short server-requested delay. Longer or unknown
                        # delays cannot fit the optional avatar's latency budget.
                        if not retry_after.isdecimal() or int(retry_after) > 1:
                            return None
                        delay = max(delay, int(retry_after))
            except (aiohttp.ClientError, TimeoutError, OSError):
                pass
            if attempt == 0:
                await asyncio.sleep(delay)
        return None


async def channel_image(context, session, url):
    if getattr(session, 'avatar_source', None) == url and hasattr(session, 'avatar_image'):
        return session.avatar_image
    app = context.application
    loader = app.bot_data.setdefault('tdb_avatar_loader', AvatarLoader())
    image = await loader.get(app.bot_data.get('aiohttp'), url)
    session.avatar_source, session.avatar_image = url, image
    return image
