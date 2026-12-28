import asyncio
import logging
import re

import aiohttp
from .client import TwitchAPIError, get_api_headers
from .oauth import helix_get


_BADGE_IMAGE = re.compile(r"https://static-cdn\.jtvnw\.net/badges/v1/[0-9a-fA-F-]+/[124]", re.ASCII)


async def _fetch_badge_map(session: aiohttp.ClientSession, url: str, titles=None):
    try:
        async with helix_get(session, url, get_api_headers, timeout=10) as resp:
            if resp.status != 200:
                logging.warning("Twitch badges HTTP %s", resp.status)
                return {}
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, TwitchAPIError) as exc:
        logging.warning("Twitch badges request failed: %s", type(exc).__name__)
        return {}

    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        logging.warning("Twitch returned an unexpected badges response")
        return {}

    result = {}
    for badge in data["data"]:
        if not isinstance(badge, dict):
            continue
        set_id = str(badge.get("set_id") or "").strip()
        versions = badge.get("versions")
        if not set_id or "/" in set_id or not isinstance(versions, list):
            continue
        for version in versions:
            if not isinstance(version, dict):
                continue
            version_id = str(version.get("id") or "").strip()
            if not version_id or "/" in version_id:
                continue
            key = f"{set_id}/{version_id}"
            for image in (version.get("image_url_2x"), version.get("image_url_1x"), version.get("image_url_4x")):
                if isinstance(image, str) and _BADGE_IMAGE.fullmatch(image):
                    result[key] = image
                    break
            if titles is not None:
                title = version.get("title")
                if isinstance(title, str) and title.strip():
                    titles[key] = title.strip()
                elif key in result:
                    titles.pop(key, None)

    return result


async def fetch_twitch_global_badge_map(session: aiohttp.ClientSession, *, titles=None):
    return await _fetch_badge_map(session, "https://api.twitch.tv/helix/chat/badges/global", titles)


async def fetch_twitch_channel_badge_map(session: aiohttp.ClientSession, channel_id: str, *, titles=None):
    if not channel_id:
        return {}
    url = f"https://api.twitch.tv/helix/chat/badges?broadcaster_id={channel_id}"
    return await _fetch_badge_map(session, url, titles)
