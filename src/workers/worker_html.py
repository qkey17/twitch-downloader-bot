import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional
from collections import Counter

from src.config import HTML_PUBLISH_MODE
from src.html_renderer import render_viewer_html, write_viewer_html
from src.html_publisher import publish_html, publish_html_local, publish_html_stream
from src.chat_spool import ChatSpool
from src.twitch_api.storyboard import fetch_preview
from src.twitch_api.clips import collect_clip_ids, fetch_clip_metadata
from src import resource_slot
from src.resource_usage import stage
from src.twitch_api import (
    fetch_7tv_emote_map,
    fetch_bttv_emote_map,
    fetch_ffz_emote_map,
    fetch_twitch_global_emote_map,
    fetch_twitch_channel_emote_maps,
    fetch_twitch_global_badge_map,
    fetch_twitch_channel_badge_map,
)


async def build_html_result(
    context,
    session,
    chat_id: int,
    fmt: str,
    meta,
    vod_url: str,
    base_stem: str,
    out_dir: Path,
    chat_rows: List[Dict] | ChatSpool,
    token_counter: Counter,
    cancel_check: Callable[[], bool] | None = None,
    publication=None,
):
    stop = threading.Event()

    def check_cancelled():
        if stop.is_set() or (cancel_check is not None and cancel_check()):
            raise RuntimeError("Загрузка была отменена.")

    sent_files: List[Dict[str, str]] = []
    html_result_ref: Optional[str] = None

    with stage('emotes_badges'):
        cdn_emotes: Dict[str, str] = {}
        combined_map: Dict[str, str] = {}
        combined_sources: Dict[str, str] = {}
        cdn_sources: Dict[str, str] = {}
        twitch_emote_id_map: Dict[str, str] = {}
        subscriber_ids: set[str] = set()
        badge_images: Dict[str, str] = {}
        badge_titles: Dict[str, str] = {}

        def add_emotes(catalog, source):
            combined_map.update(catalog)
            combined_sources.update(dict.fromkeys(catalog, source))

        # 7TV
        if meta.channel_id:
            check_cancelled()
            m = await fetch_7tv_emote_map(session, meta.channel_id)
            check_cancelled()
            add_emotes(m, "7tv")

        # BTTV
        if meta.channel_id:
            check_cancelled()
            m = await fetch_bttv_emote_map(session, meta.channel_id, cancel_check=cancel_check)
            check_cancelled()
            add_emotes(m, "bttv")

        # FFZ
        if meta.channel:
            check_cancelled()
            m = await fetch_ffz_emote_map(session, meta.channel, cancel_check=cancel_check)
            check_cancelled()
            add_emotes(m, "ffz")

        # Twitch Global
        check_cancelled()
        m = await fetch_twitch_global_emote_map(session)
        check_cancelled()
        add_emotes(m, "global")
        global_emote_urls = set(m.values())

        # Twitch Channel
        if meta.channel_id:
            check_cancelled()
            name_map, id_map = await fetch_twitch_channel_emote_maps(session, meta.channel_id, subscriber_ids=subscriber_ids)
            check_cancelled()
            add_emotes(name_map, "twitch")
            twitch_emote_id_map.update(id_map)
            # Channel/subscriber emotes should be available even if the text scan misses
            # a token boundary or the row has no fragment metadata.
            cdn_emotes.update(name_map)
            cdn_emotes.update(id_map)
            subscriber_urls = {id_map[key] for key in subscriber_ids}
            for name, url in name_map.items():
                source = "other" if url in subscriber_urls else "twitch"
                combined_sources[name] = cdn_sources[name] = source
            for key in id_map:
                cdn_sources[key] = "other" if key in subscriber_ids else "twitch"

        # Twitch badges
        check_cancelled()
        badge_images.update(await fetch_twitch_global_badge_map(session, titles=badge_titles))
        check_cancelled()
        if meta.channel_id:
            check_cancelled()
            badge_images.update(await fetch_twitch_channel_badge_map(session, str(meta.channel_id), titles=badge_titles))
            check_cancelled()

    preview_assets = await fetch_preview(session, meta, check_cancelled)
    check_cancelled()

    def analyze_chat():
        targets = set()
        targets_by_id = set()
        global_ids = set()
        used_subscriber_ids = set()
        clip_ids = {}

        rows = chat_rows.iter_rows() if isinstance(chat_rows, ChatSpool) else iter(chat_rows)
        try:
            for row in rows:
                check_cancelled()
                text = row.get("text") or ""
                collect_clip_ids(text, clip_ids)
                for word in text.split():
                    if word in combined_map:
                        targets.add(word)

                for fragment in row.get("fragments") or []:
                    if not isinstance(fragment, dict):
                        continue
                    frag_text = (fragment.get("text") or "").strip()
                    if frag_text and frag_text in combined_map:
                        targets.add(frag_text)

                    emote = fragment.get("emote")
                    nested_id = (emote.get("emoteID") or emote.get("id")) if isinstance(emote, dict) else None
                    if nested_id and str(nested_id) in twitch_emote_id_map:
                        targets_by_id.add(str(nested_id))
                    emote_id = fragment.get("emoteID") or nested_id
                    if emote_id:
                        emote_id = str(emote_id)
                        url = f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/default/dark/1.0"
                        if url in global_emote_urls:
                            global_ids.add(emote_id)
                        elif emote_id in subscriber_ids:
                            used_subscriber_ids.add(emote_id)
        finally:
            close = getattr(rows, "close", None)
            if close is not None:
                close()

        # HTML ONLINE — используем CDN ссылки эмоутов
        for name in targets:
            cdn_emotes[name] = combined_map[name]
            cdn_sources[name] = combined_sources[name]
        for emote_id in targets_by_id:
            cdn_emotes[emote_id] = twitch_emote_id_map[emote_id]
            if cdn_emotes[emote_id] in global_emote_urls:
                cdn_sources[emote_id] = "global"
            else:
                cdn_sources[emote_id] = "other" if emote_id in subscriber_ids else "twitch"

        check_cancelled()
        return clip_ids, dict(
            title=(meta.title or "—"),
            channel=(meta.channel or "—"),
            vod_url=vod_url,
            created_at=meta.created_at,
            duration_seconds=getattr(meta, "length_seconds", None),
            thumbnail_preview_url=meta.thumbnail_preview_url,
            thumbnail_full_url = meta.thumbnail_full_url,
            mode="online",
            channel_id=meta.channel_id,
            channel_login=getattr(meta, "channel_login", None),
            local_emotes={},
            cdn_emotes=cdn_emotes,
            badge_images=badge_images,
            badge_titles=badge_titles,
            cdn_emote_sources=cdn_sources,
            global_twitch_emote_ids=sorted(global_ids),
            subscriber_twitch_emote_ids=sorted(used_subscriber_ids),
            preview_assets=preview_assets,
            captured_during_live=getattr(meta, 'is_live', None) is True,
        )

    def render_and_publish(options):
        if isinstance(chat_rows, ChatSpool):
            if HTML_PUBLISH_MODE not in {"local", "public"}:
                raise ValueError(f"Unsupported HTML publication mode: {HTML_PUBLISH_MODE}")

            def write_content(output):
                write_viewer_html(output, chat_rows.iter_rows(), **options,
                                  cancel_check=lambda: stop.is_set() or (cancel_check and cancel_check()))

            return publish_html_stream(
                write_content, local=HTML_PUBLISH_MODE == "local",
                cancel_check=lambda: stop.is_set() or (cancel_check and cancel_check()),
                publication=publication,
            )

        # Retain the small, in-memory compatibility interface for direct callers.
        html_text = render_viewer_html(chat_rows=chat_rows, **options)

        check_cancelled()
        if HTML_PUBLISH_MODE == "local":
            html_result_ref = publish_html_local(html_text)
        elif HTML_PUBLISH_MODE == "public":
            html_result_ref = publish_html(html_text)
        else:
            raise ValueError(f"Unsupported HTML publication mode: {HTML_PUBLISH_MODE}")

        return html_result_ref

    with stage('analysis_html_publication'):
        clip_ids, options = await resource_slot.blocking('chat_analysis', analyze_chat,
            check=lambda: resource_slot.check_chat(cancel_check), on_cancel=stop.set)
        check_cancelled()
        clips = await fetch_clip_metadata(session, clip_ids)
        if clips:
            options["clips"] = clips
        check_cancelled()
        html_result_ref = await resource_slot.blocking('html_render_publish', render_and_publish, options,
            check=lambda: resource_slot.check_chat(cancel_check), on_cancel=stop.set)

    return sent_files, html_result_ref
