"""Boundary between channel browsing and the optional recording provider."""
import asyncio
from dataclasses import dataclass
import logging

import aiohttp

from src import resource_slot
from src.twitch_api import vodvod as provider
from src.ui.ui_formatters import fmt_hhmmss, vod_metadata_text


@dataclass(frozen=True, slots=True)
class HiddenVod:
    identity: provider.Identity
    title: str
    archive_id: str | None = None

    def matches_archive(self, vod):
        # The caller has already verified the broadcaster. A conflicting
        # stream ID must never be overridden by an equal title or date.
        from src.channel_archive import timestamp
        if vod.stream_id:
            return vod.stream_id == self.stream_id
        return timestamp(vod.created_at) == self.identity.epoch

    @property
    def id(self):
        # Namespaced UI key only. Never a Twitch video ID.
        return 'hidden:' + self.identity.uuid

    @property
    def stream_id(self):
        return self.identity.stream_id

    @property
    def created_at(self):
        return self.identity.start

    def caption(self, channel=None):
        return vod_metadata_text(channel or self.identity.login, self.title,
                                 fmt_hhmmss(self.identity.duration), self.created_at) + "\n⚫️ Не опубликован"


async def discover(login):
    if not provider.configured():
        return ()
    try:
        async with asyncio.timeout(2), aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            rows = await provider.metadata(session, login)
            return tuple(HiddenVod(identity, title) for identity, title in rows)
    except Exception as exc:
        logging.getLogger(__name__).debug('Optional catalogue unavailable: %s', type(exc).__name__)
        return ()


async def preview(owner, item):
    """One bounded keyframe in memory. FFmpeg receives no URLs or credentials."""
    from src.video_range_parts import _spawn, _terminate, finish
    from src.ui.channel_image import ChannelImage, MAX_OUTPUT
    if not provider.enabled(owner):
        return None
    try:
        async with asyncio.timeout(4):
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                data = await provider.preview_bytes(session, owner, item.identity)
            if not data:
                return None
            async with resource_slot.section('video_preview', timeout=.25):
                provider.require_enabled(owner)
                pipe = asyncio.subprocess.PIPE
                process = await _spawn(
                    'ffmpeg', '-v', 'error', '-xerror', '-threads', '1', '-analyzeduration', '1',
                    '-probesize', '32768', '-skip_frame', 'nokey', '-protocol_whitelist', 'pipe',
                    '-f', 'mpegts', '-i', 'pipe:0', '-map', '0:v:0', '-an', '-frames:v', '1',
                    '-vf', 'scale=320:180', '-threads', '1', '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1',
                    stdin=pipe, stdout=pipe, stderr=pipe)
                try:
                    image, errors = await process.communicate(data)
                finally:
                    if process.returncode is None:
                        await finish(_terminate(process))
                if (not process.returncode and not errors and 4 < len(image) <= MAX_OUTPUT
                        and image.startswith(b'\xff\xd8') and image.endswith(b'\xff\xd9') and provider.enabled(owner)):
                    return ChannelImage(image)
    except Exception as exc:
        logging.getLogger(__name__).debug('Optional preview unavailable: %s', type(exc).__name__)
    return None
