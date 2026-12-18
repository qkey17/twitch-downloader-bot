import time
import logging
import threading
import asyncio
import sys
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Tuple, List, Dict, Optional

from src.config import (
    FETCH_DELAY_MAX, GQL_MAX_RETRIES, GQL_TIMEOUT_S,
    OUT_DIR, SPOOL_DIR, SPOOL_BATCH_MESSAGES, SPOOL_BATCH_BYTES,
)
from src.chat_spool import ChatSpool, encode_row
from src.pagination_diagnostics import begin
from src.resource_usage import log_resources, stage
from .worker_io import run_blocking
from src import resource_slot
from src.twitch_api import fetch_vod_meta, gql_fetch_comments, get_client_id
from src.ui.ui import fmt_hhmmss

from .worker_progress import make_progress_updater
from .worker_html import build_html_result

from src.handlers.handlers_state import clear_cancel, is_cancelled, raise_if_cancelled

SPOOL_BATCH_MAX_AGE = 2.0
# Bound a stalled iterator (including a server-supplied Retry-After) by
# the ordinary Twitch request/retry budget while chat demand is published.
COMMENT_WAIT = GQL_MAX_RETRIES * (GQL_TIMEOUT_S + FETCH_DELAY_MAX + .2)


async def download_and_send(
    context,
    chat_id: int,
    progress_message_id: int,
    vod_url: str,
    vod_id: str,
    fmt: str,
    operation_id: str | None = None,
    publication=None,
) -> Tuple[Dict, Dict, List[Dict[str, str]], Optional[str]]:
    started_at = time.monotonic()
    spool = None
    spool_bytes = 0
    spool_transactions = spool_batch_max_messages = 0
    spool_slot_wait = spool_slot_hold = spool_first_slot_wait = 0.0
    stop = threading.Event()
    cancel_check = lambda: stop.is_set() or is_cancelled(context, operation_id)
    diagnostic = begin(vod_id)
    try:
        # Direct callers without an operation token retain the legacy behavior;
        # production runs clear stale cancellation state when they are reserved.
        if operation_id is None:
            clear_cancel(context)
        else:
            raise_if_cancelled(context, operation_id)

        session = context.application.bot_data["aiohttp"]
        client_id = get_client_id()

        raise_if_cancelled(context, operation_id)
        with stage('vod_metadata'):
            meta = await fetch_vod_meta(
                session,
                client_id,
                vod_id,
                cancel_check=lambda: is_cancelled(context, operation_id),
            )
            raise_if_cancelled(context, operation_id)

        live = getattr(meta, 'is_live', None)
        meta_dict = {
            "title": meta.title,
            "channel": meta.channel,
            "channel_id": getattr(meta, "channel_id", None),
            "length_seconds": meta.length_seconds,
            "vod_len": fmt_hhmmss(int(meta.length_seconds)) if isinstance(meta.length_seconds, int) else "—",
            "created_at": meta.created_at,
            "thumbnail_preview_url": meta.thumbnail_preview_url,
            "thumbnail_full_url": meta.thumbnail_full_url,
            "captured_during_live": live,
        }

        out_dir = Path(OUT_DIR)
        out_dir.mkdir(exist_ok=True)

        safe_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_stem = f"vod_{vod_id}_{safe_ts}_{fmt}"

        from src.ui.live_status import from_metadata
        progress = make_progress_updater(context, chat_id, progress_message_id,
                                         dict(meta_dict, live_state=from_metadata(meta)), vod_url, fmt)

        progress_interval_s = 0.5
        progress_every_n = 200

        raise_if_cancelled(context, operation_id)
        await progress(0, 0, done=False)
        last_progress_time = time.monotonic()
        last_progress_messages = 0
        raise_if_cancelled(context, operation_id)

        async with AsyncExitStack() as capture:
            capture.enter_context(stage('messages_spool'))
            reserved = await capture.enter_async_context(resource_slot.reserve_demand(
                check=lambda: raise_if_cancelled(context, operation_id)))
            if reserved:
                capture.enter_context(stage('chat_demand'))
            comment_iter = gql_fetch_comments(
                session,
                client_id,
                vod_id,
                cancel_check=lambda: is_cancelled(context, operation_id),
            )
            if close := getattr(comment_iter, 'aclose', None):
                capture.push_async_callback(close)

            try:
                raise_if_cancelled(context, operation_id)
                first = await asyncio.wait_for(comment_iter.__anext__(), timeout=10)
                raise_if_cancelled(context, operation_id)
            except StopAsyncIteration:
                raise RuntimeError("CHAT_EMPTY")

            spool = ChatSpool(SPOOL_DIR)
            await run_blocking(spool.open, on_cancel=stop.set)
            batch = []
            batch_bytes = 0
            batch_started = None
            received = 0

            async def flush():
                nonlocal batch, batch_bytes, batch_started, spool_bytes
                nonlocal spool_transactions, spool_batch_max_messages, spool_slot_wait, spool_slot_hold
                nonlocal spool_first_slot_wait
                if not batch:
                    return
                pending_batch, batch = batch, []
                batch_bytes = 0
                batch_started = None
                previous_count = spool.messages
                requested = time.monotonic()
                acquired = None
                try:
                    async with resource_slot.section('chat_spool', check=lambda: resource_slot.check_chat(cancel_check)):
                        if resource_slot.enabled():
                            acquired = time.monotonic()
                        await run_blocking(spool.append_batch, pending_batch, cancel_check, on_cancel=stop.set)
                finally:
                    if acquired is not None:
                        waited = acquired - requested
                        if spool_transactions == 0:
                            spool_first_slot_wait = waited
                        spool_slot_wait += waited
                        spool_slot_hold += time.monotonic() - acquired
                    committed = spool.messages - previous_count
                    if committed:
                        spool_transactions += 1
                        spool_batch_max_messages = max(spool_batch_max_messages, committed)
                if diagnostic is not None:
                    diagnostic.event('spool_checkpoint', spooled_total=spool.messages)
                spool_bytes = spool.size_bytes()
                if spool.messages % 5000 == 0:
                    log_resources("chat_spooled", messages=spool.messages, spool_bytes=spool_bytes)

            async def save(comment):
                nonlocal batch_bytes, batch_started, received, last_progress_time, last_progress_messages
                raise_if_cancelled(context, operation_id)
                offset, created_at, user, text, fragments, color, badges = comment
                t = fmt_hhmmss(int(offset)) if isinstance(offset, (int, float)) else "00:00:00"
                row = {"t": t, "user": user, "text": text, "fragments": fragments,
                       "color": color, "badges": badges}
                for key in ('login', 'message_id', 'author_id'):
                    value = getattr(comment, key, None)
                    if value:
                        row[key] = value
                if isinstance(created_at, str) and created_at:
                    row['created_at'] = created_at
                encoded = encode_row(row)
                size = len(encoded[1].encode("utf-8"))
                if batch and (batch_bytes + size > SPOOL_BATCH_BYTES
                              or time.monotonic() - batch_started >= SPOOL_BATCH_MAX_AGE):
                    await flush()
                    raise_if_cancelled(context, operation_id)
                if not batch:
                    batch_started = time.monotonic()
                batch.append(encoded)
                batch_bytes += size
                received += 1
                if len(batch) >= SPOOL_BATCH_MESSAGES or batch_bytes >= SPOOL_BATCH_BYTES:
                    await flush()
                if spool.messages != last_progress_messages and (
                    received % progress_every_n == 0 or time.monotonic() - last_progress_time >= progress_interval_s
                ):
                    await progress(spool.messages, spool.unique_users, done=False)
                    last_progress_time = time.monotonic()
                    last_progress_messages = spool.messages
                    raise_if_cancelled(context, operation_id)

            await save(first)
            while True:
                try:
                    async with asyncio.timeout(COMMENT_WAIT if reserved else None):
                        comment = await anext(comment_iter)
                except StopAsyncIteration:
                    break
                await save(comment)
            await flush()
            raise_if_cancelled(context, operation_id)

        await progress(spool.messages, spool.unique_users, done=True)
        raise_if_cancelled(context, operation_id)

        # Reaching the end of Twitch's available chat is only conclusive for
        # a known non-LIVE VOD. An unavailable LIVE lookup is left unknown.
        if type(live) is bool:
            meta_dict["capture_complete"] = not live

        sent_files: List[Dict[str, str]] = []
        html_result_ref: Optional[str] = None

        if publication is not None:
            publication.meta = meta_dict
            publication.stats = {"messages":spool.messages,"unique_users":spool.unique_users,"parts":0}
        sent_files, html_result_ref = await build_html_result(
            context=context,
            session=session,
            chat_id=chat_id,
            fmt=fmt,
            meta=meta,
            vod_url=vod_url,
            base_stem=base_stem,
            out_dir=out_dir,
            chat_rows=spool,
            token_counter=None,
            cancel_check=cancel_check,
            publication=publication,
        )

        meta_dict["html_url"] = html_result_ref

        stats = {
            "messages": spool.messages,
            "unique_users": spool.unique_users,
            "parts": len(sent_files),
        }

        return meta_dict, stats, sent_files, html_result_ref

    finally:
        if diagnostic is not None:
            failure = sys.exc_info()[1]
            if failure is not None:
                diagnostic.error('worker', failure)
            diagnostic.close('cancelled' if isinstance(failure, asyncio.CancelledError) or is_cancelled(context, operation_id)
                             else 'error' if failure is not None else 'success',
                             spool.messages if spool is not None else None)
        try:
            if spool is not None:
                try:
                    await run_blocking(spool.close)
                except OSError as exc:
                    logging.getLogger(__name__).warning("Temporary chat cleanup failed: %s", type(exc).__name__)
        finally:
            clear_cancel(context, operation_id)
            log_resources("chat_operation_end", messages=spool.messages if spool else 0,
                          spool_bytes=spool_bytes, elapsed_seconds=round(time.monotonic() - started_at, 3),
                          spool_transactions=spool_transactions,
                          spool_batch_max_messages=spool_batch_max_messages,
                          spool_first_slot_wait_ms=round(spool_first_slot_wait * 1000),
                          spool_slot_wait_ms=round(spool_slot_wait * 1000),
                          spool_slot_hold_ms=round(spool_slot_hold * 1000))
