# handlers_vod.py
import logging
import asyncio
from src.resource_usage import OperationTelemetry, observe_operation, record_failure, stage
import re
import secrets
from contextlib import nullcontext
from src.twitch_api import fetch_vod_meta, get_client_id
from src.twitch_api.client import TwitchAPIError

from telegram import Update, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from src.database import database as db
from src.database import db_results as results
from src import resource_slot
from src.workers.worker_io import run_blocking
from src import config
from src.workers.download_worker import download_and_send
from src.config import HTML_PUBLISH_MODE
from src.html_publisher import (
    is_local_html_reference,
    local_published_html_status,
)
from .handlers_state import (
    is_busy,
    input_busy,
    is_globally_busy,
    begin_download,
    finish_download,
    set_cancel,
    is_cancelled,
    CANCELLED_MESSAGE,
)
from src.ui.ui_history import build_history_page
from src.ui.callbacks import CallbackReply
from src.ui.live_status import from_metadata, lines
from src.ui.ui_labels import READY_UNAVAILABLE, STALE_ACTION_NOTICE
from src.ui.ui_keyboards import chat_link_button, vod_link_button
from src.ui.ui_constants import CB_PENDING_CANCEL


def _make_item(meta, stats, vod_url, fmt):
    return {
        "channel": meta.get("channel"),
        "title": meta.get("title"),
        "created_at": meta.get("created_at"),
        "length_seconds": meta.get("length_seconds"),
        "messages": stats.get("messages"),
        "unique_users": stats.get("unique_users"),
        "vod_url": vod_url,
        "fmt": fmt,
        "html_url": meta.get("html_url"),
        "captured_during_live": meta.get('captured_during_live') is True,
        **({"thumbnail_preview_url": meta["thumbnail_preview_url"]} if "thumbnail_preview_url" in meta else
           {"thumbnail_url": meta["thumbnail_url"]} if "thumbnail_url" in meta else {}),
    }


def _build_card(item):
    cards, _ = build_history_page([item], page=0, per_page=1)
    if not cards:
        return None, None
    return cards[0]


def _cache_entry_has_usable_output(cached: dict | None, fmt: str) -> bool:
    if not cached:
        return False
    if fmt != "html_online":
        return True

    meta = cached.get("meta") or {}
    html_url = cached.get("html_url") or meta.get("html_url")
    if not html_url:
        return False

    if HTML_PUBLISH_MODE == "local":
        return is_local_html_reference(html_url) and local_published_html_status(html_url) is True

    # Unknown URLs may belong to a separate storage service; only invalidate
    # entries that this local publisher can verify as missing or unreadable.
    return local_published_html_status(html_url) is not False


def _html_button_url(html_ref: str | None) -> str | None:
    if HTML_PUBLISH_MODE != "public" or not html_ref or is_local_html_reference(html_ref):
        return None
    return html_ref


async def _result_card(context, chat_id, item, html_url, ready, owner_id):
    from src.ui.live_status import observe
    from src.ui.vod_card_actions import vod_actions

    if ready and html_url:
        item = dict(item, html_url=html_url)
    vod_id = (ready or {}).get('vod_id') or str(item.get('vod_url') or '').rsplit('/', 1)[-1]
    item = dict(item, live_state=await observe(context, vod_id))
    text, _ = _build_card(item)
    if not text:
        return item, text, None
    url = _html_button_url(html_url)
    actions = [[chat_link_button(url)]] if url else []
    actions.append([vod_link_button(item.get('vod_url'))])
    keyboard = vod_actions(context, owner_id, chat_id, InlineKeyboardMarkup(actions), ready=ready)
    return item, text, keyboard


async def _edit_progress_message_with_card(context, chat_id: int, message_id: int, item: dict, html_url: str | None = None,
                                         *, current=lambda: True, ui_lock=None, photo=False, on_photo=None, ready=None, owner_id=None, fresh=False, before_render=None, denied_markup=None, on_denied=None, access=None):
    from src.ui.result_preview import resolve_preview, render_card, caption_fits, cleanup_card
    item, text, final_kb = await _result_card(context, chat_id, item, html_url, ready, owner_id)
    if not text:
        return
    from src.ui.card_images import item_image
    url = await resolve_preview(context,item) if current() and caption_fits(text) else None
    from src.chat_access import ReadAccess
    access = access or (ReadAccess(context, owner_id, ready['vod_id']) if ready and owner_id is not None else None)
    async with ui_lock or nullcontext():
        if not current():
            return False
        notice = await access() if access else None
        if not current():
            return False
        if notice:
            shown = await render_card(context.bot, chat_id, notice, denied_markup, message_id=message_id,
                                      photo=photo, current=current, file_context=context)
            if shown is not None and current() and on_denied:
                on_denied(shown)
            await cleanup_card(context.bot, chat_id, shown)
            return False
        if before_render is not None:
            failure = await before_render()
            if failure:
                shown = await render_card(context.bot, chat_id, failure, denied_markup, message_id=message_id,
                                          photo=photo, current=current, file_context=context)
                await cleanup_card(context.bot, chat_id, shown)
                return False
        shown = await render_card(context.bot,chat_id,text,final_kb,url or item_image(item),
            message_id=message_id,photo=photo,current=current,file_context=context,
            authorize=access, denied_markup=denied_markup)
        if shown is not None and getattr(shown, 'denial', None):
            if current() and on_denied:on_denied(shown)
            await cleanup_card(context.bot,chat_id,shown)
            return False
        if shown is not None and on_photo:on_photo()
    await cleanup_card(context.bot,chat_id,shown)
    return shown is not None


async def _send_card_with_buttons(context, chat_id, item, html_url=None, *, ready=None, owner_id=None):
    from src.ui.result_preview import send_card
    item, text, keyboard = await _result_card(context, chat_id, item, html_url, ready, owner_id)
    if text:
        from src.chat_access import ReadAccess
        access = ReadAccess(context, owner_id, ready['vod_id']) if ready and owner_id is not None else None
        await send_card(context, chat_id, text, keyboard, item, authorize=access)


def ready_generation(vod_id, generation=None):
    current = results.get_ready_result(vod_id)
    if generation is None or current and current.get('id') == generation:
        return current
    from src.ready_html import _row, HtmlUnavailable
    try:
        if not isinstance(generation,str) or not re.fullmatch('[0-9a-f]{32}',generation):
            return None
        row = _row(vod_id,generation)
        if results.file_status(row) != 'available' or not results._reference_matches(row):
            return None
        row['meta'],row['stats'] = results._payload(row)
        return row
    except (HtmlUnavailable,ValueError,TypeError,OSError):
        return None


async def prepare_vod_choice(message, context, user_id, vod_id, *, is_current, back=None,
                             on_start=None, ready_only=False):
    """Open a ready offer or start the active HTML-only flow from a current card."""
    from .handlers_chat import offer_chat
    from src.vod_scheduler import scheduler, INPUT_TICKET
    from types import SimpleNamespace

    if not is_current():
        return 'stale'
    vod_id = results.normalize_vod_id(vod_id)
    ready = results.get_ready_result(vod_id)
    if ready:
        shown = await offer_chat(message, context, user_id, ready, is_current, back, on_start)
        return 'denied' if shown is False else 'ready'
    if ready_only:
        await message.reply_text(READY_UNAVAILABLE)
        return 'missing'

    if input_busy(context) or context.user_data.get("vod_link_lookup"):
        await message.reply_text("⏳ Дождитесь завершения предыдущего запроса")
        return 'busy'
    if is_globally_busy(context, vod_id):
        await message.reply_text("Сейчас обрабатывается чат VOD. Повторите попытку позже.")
        return 'busy'

    client_id = get_client_id()
    session = context.application.bot_data["aiohttp"]
    # Direct input may already own a ticket; transfer it once in reserve().
    manager = scheduler(context.application)
    existing = INPUT_TICKET.get()
    ticket = token = None
    if existing is None or existing[0] is not manager or not existing[1]:
        ticket = manager.prepare_input(vod_id)
        if ticket is None:
            await message.reply_text('Очередь недоступна. Повторите запрос позже.')
            return 'busy'
        token = INPUT_TICKET.set(ticket)

    lookup = object()
    context.user_data["vod_link_lookup"] = lookup
    try:
        meta = await fetch_vod_meta(session, client_id, vod_id)
        if context.user_data.get("vod_link_lookup") is not lookup or not is_current():
            return 'stale'
        ready = results.get_ready_result(vod_id)
        if ready:
            shown = await offer_chat(message, context, user_id, ready, is_current, back, on_start)
            return 'denied' if shown is False else 'ready'
        if is_globally_busy(context, vod_id):
            await message.reply_text("Сейчас обрабатывается чат VOD. Повторите попытку позже.")
            return 'busy'
        if not meta or not getattr(meta, "length_seconds", None):
            await message.reply_text('⚠️ VOD не найден или недоступен')
            return 'missing'
        request = SimpleNamespace(callback_query=SimpleNamespace(message=message),
                                  effective_user=SimpleNamespace(id=user_id))
        started = await _start_download(request, context, vod_id,
                                        initial_meta=dict(vars(meta), live_state=from_metadata(meta)))
        return 'started' if started else 'busy'
    except (TwitchAPIError, config.ConfigurationError):
        if context.user_data.get("vod_link_lookup") is lookup and is_current():
            await message.reply_text('Не удалось получить данные VOD. Повторите попытку позже.')
            return 'error'
        return 'stale'
    finally:
        if context.user_data.get("vod_link_lookup") is lookup:
            context.user_data.pop("vod_link_lookup", None)
        if ticket is not None:
            manager.release_input(ticket)
            INPUT_TICKET.reset(token)


# ------ Cancel pending download (кнопка отмены в прогрессе) ------
async def pending_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    reply = CallbackReply(q)

    match = re.fullmatch(re.escape(CB_PENDING_CANCEL) + r':([0-9a-f]{32})', q.data or '')
    jobs = context.user_data.get('vod_jobs', {})
    job = jobs.get(match[1]) if match else None
    if job is None and match:
        job = next((j for j in jobs.values() if j.participants is not None
                    and match[1] in j.participants.members),None)
    if job is not None:
        group = job.participants
        part = group.members.get(match[1]) if group is not None and match else None
        target = part.context if part is not None else job.context
        record = target.user_data.get('download_ui') if target is not None else None
        if (not record or not q.message or record['owner'] != update.effective_user.id
                or group is not None and (part is None or not part.active or part.owner!=update.effective_user.id)
                or record['operation'] != job.id
                or target.user_data.get('vod_active_operation') != job.id
                or (record['chat'],record['message']) != (q.message.chat_id,q.message.message_id)):
            await reply.send(STALE_ACTION_NOTICE);return
        if not await reply.send():return
        from src.vod_scheduler import scheduler
        manager = scheduler(context.application)
        if group is not None:
            if job.committing:return
            from src.vod_cancellation import request_member, finish_member
            selected = request_member(manager, job, part)
            if selected:await finish_member(manager, job, selected, wait_last=False)
            return
        waiting = job.state == 'waiting'
        if not manager.cancel(job):return
        if waiting:
            delivery = getattr(job,'delivery',None)
            if delivery is not None:await delivery.wait()
            await _show_cancelled(target,record['chat'],record['message'],record)
        return
    if jobs:
        await reply.send(STALE_ACTION_NOTICE);return

    record = context.user_data.get('download_ui')
    operation = context.user_data.get('vod_active_operation')
    if record:
        if (q.data != CB_PENDING_CANCEL + ':' + record['operation'] or not q.message
                or record['owner'] != update.effective_user.id
                or (record['chat'], record['message']) != (q.message.chat_id, q.message.message_id)
                or context.user_data.get('vod_active_operation') != record['operation']):
            await reply.send(STALE_ACTION_NOTICE)
            return
    if is_busy(context):
        if await reply.send():
            if (context.user_data.get('vod_active_operation') == operation
                    and (record is None or context.user_data.get('download_ui') is record)
                    and is_busy(context)):
                set_cancel(context, True)
    else:
        await reply.send(STALE_ACTION_NOTICE)


def compatibility_key(vod_id, regenerate=False):
    key = (vod_id, 'html_online', HTML_PUBLISH_MODE)
    return key + ('regeneration',) if regenerate else key


def vod_conflict(context, vod_id, *, regenerate=False):
    """Read existing jobs only; compatible first-request and regeneration joins remain eligible."""
    manager = context.application.bot_data.get('tdb_vod_scheduler')
    if manager is None:
        return False
    key = compatibility_key(vod_id, regenerate)
    for job in manager.jobs.values():
        if job.vod == vod_id and not job.processing_done:
            return not (key is not None and job.compatibility == key and job.participants is not None
                        and job.participants.accepting and not job.cancelled)
    return False


async def _start_download(update,context,vod_id,regenerate=False, *, initial_meta=None, callback_reply=None, expected_generation=None):
    from src.vod_scheduler import scheduler
    from src.job_context import JobContext
    from src.workers.worker_progress import _build_progress_card, cancel_keyboard, safe_edit_html
    from src.ui.result_preview import render_card, cleanup_card, finish_error_card
    from src.ui.card_images import item_image
    from .handlers_vod_info import information_text
    from src.ui.ui_formatters import _fmt_len
    owner = update.effective_user.id
    from src.chat_access import start_notice
    notice = await start_notice(context, owner, vod_id, regenerate)
    if notice:
        if callback_reply is not None:
            await callback_reply.send(notice)
        else:
            await update.callback_query.message.reply_text(notice)
        return False
    if expected_generation is not None:
        selected = results.get_ready_result(vod_id)
        if not selected or selected.get('id') != expected_generation:
            if callback_reply is not None:
                await callback_reply.send(STALE_ACTION_NOTICE)
            return False
    if not getattr(update.callback_query.message, 'current', lambda: True)():
        return False
    manager = scheduler(context.application)
    key = compatibility_key(vod_id, regenerate)
    participation_id = secrets.token_hex(16)
    job, refusal = manager.reserve(owner,vod_id,compatibility=key,participation_id=participation_id)
    if job is None:
        if callback_reply is not None:
            if refusal in ('Этот VOD уже обрабатывается или ожидает в очереди.',
                           'Лимит участников обработки достигнут или вы уже участвуете.'):
                from src.ui.ui_labels import VOD_BUSY_NOTICE
                await callback_reply.send(VOD_BUSY_NOTICE)
                return False
            await callback_reply.send()
        await update.callback_query.message.reply_text(refusal)
        return False
    joined = job.context is not None
    group = job.participants
    part = group.members[participation_id] if group is not None else None
    context = JobContext(context,job)
    context.participant_owner = owner
    if not joined:
        job.context = context
        job.expected_generation = expected_generation
    context.shared_user_data.setdefault('vod_jobs',{})[job.id] = job
    context.user_data['ready_preview_request'] = object()
    q = update.callback_query
    vod_url = f'https://www.twitch.tv/videos/{vod_id}'
    operation_id = begin_download(context)
    context.shared_user_data['vod_active_operation'] = operation_id
    context.shared_user_data['vod_busy'] = True
    if not joined:
        job.telemetry = OperationTelemetry(operation_id)
        job.telemetry.begin()
        job.delivery = asyncio.Event()
    telemetry = job.telemetry
    delivery = part.ready if part is not None else job.delivery
    ui = dict(operation=operation_id,chat=q.message.chat_id,message=q.message.message_id,
              owner=owner,vod_id=vod_id,regenerate=regenerate,expected_generation=expected_generation,
              origin=getattr(q.message,'download_origin',None),request=context.user_data.get('chat_request'),
              direct=bool(getattr(q.message,'direct_vod',False)),meta=dict(initial_meta or {}),
              ui_lock=getattr(q.message,'ui_lock',None) or asyncio.Lock(),render_lock=asyncio.Lock(),
              phase='waiting',photo=bool(getattr(q.message,'photo',False)))
    thumbnail = getattr(q.message,'thumbnail_url',None)
    if thumbnail is not None and not ui['meta'].get('thumbnail_preview_url'):
        ui['meta']['thumbnail_preview_url'] = thumbnail
    context.user_data['download_ui'] = ui
    context.shared_user_data['download_ui'] = ui
    if part is not None:
        ui['cancel_token']=part.id
        group.bind(part,context)
    meta = initial_meta or {}

    async def runner_coro():
        ui['phase']='running'
        if not is_cancelled(context,operation_id):
            await safe_edit_html(context,ui['chat'],ui['message'],_build_progress_card(meta,vod_url,0,0,False))
        if is_cancelled(context,operation_id):
            finish_download(context,operation_id)
            if group is None:await _show_cancelled(context,ui['chat'],ui['message'],ui)
            return
        return await _runner(context=context,chat_id=ui['chat'],progress_message_id=ui['message'],
                             vod_url=vod_url,vod_id=vod_id,fmt='html_online',user_id=owner,
                             operation_id=operation_id,_telemetry=telemetry)

    # A successful initial card from ANY participant may arm the same worker.
    # pump() still refuses to run it until at least one active card is ready.
    if group is not None and not joined:job.factory = runner_coro
    startup_error = None
    ack_pending = callback_reply is not None
    admission_lost = False
    def initial_current():
        return (manager.jobs.get(job.id) is job and not job.cancelled
                and (part is None or part.active) and getattr(q.message,'current',lambda:True)())
    try:
        if callback_reply is not None:
            if not await callback_reply.send():
                raise RuntimeError('callback_ack_failed')
            ack_pending = False
        if not initial_current():
            admission_lost = True
            raise RuntimeError('admission_closed')
        queue_text = information_text((meta.get('channel') or '—')[:120],
                                      (meta.get('title') or 'Без названия')[:240],
                                      _fmt_len(meta.get('length_seconds')),meta.get('created_at'),is_live=bool(lines(meta)))
        queue_text += '\n🕒 В очереди — обработка начнётся автоматически'
        text = group.latest if group is not None and group.latest is not None else queue_text
        async with asyncio.timeout(15):
            ui['last_text']=text
            image=item_image(dict(meta,thumbnail_preview_url=thumbnail) if thumbnail is not None else meta)
            if not job.cancelled and (part is None or part.active):
                shown=await render_card(context.bot,ui['chat'],text,cancel_keyboard(context),image,
                                        message_id=ui['message'],photo=ui['photo'],file_context=context,current=initial_current)
                if shown is None:
                    if not initial_current():
                        admission_lost = True
                        raise RuntimeError('admission_closed')
                    raise RuntimeError('queue_media_delivery_unknown')
                ui.update(photo=shown.photo,message=shown.message_id)
                on_bind=getattr(q.message,'on_bind',None)
                if on_bind:on_bind(shown)
                await cleanup_card(context.bot,ui['chat'],shown)
    except BaseException as exc:
        startup_error=exc
        if part is not None:
            part.active=False
            await group.detach(part)
            # A failed UI must not cancel a worker owned by other participants.
            if not any(p.active for p in group.members.values()) and not job.committing:
                if job.state=='waiting':manager.drop(job,'error')
                else:manager.cancel(job)
        else:
            telemetry.fail(exc)
            manager.drop(job,'error')
        try:
            if not ack_pending and not admission_lost:
                await q.message.edit_text('Не удалось начать обработку. Выберите VOD заново.')
        finally:
            manager.release_context(job,context)
            if context.user_data.get('download_ui') is ui:context.user_data.pop('download_ui',None)
    finally:
        delivery.set()
        if not joined:job.delivery.set()
    if not job.cancelled and manager.jobs.get(job.id) is job and job.state=='waiting':
        try:
            manager.arm(job,job.factory if group is not None else runner_coro)
        except BaseException as exc:
            telemetry.fail(exc)
            try:
                await manager._notify_start_failure(job)
            finally:
                manager.drop(job,'error')
            raise
    if startup_error is not None:
        if group is not None and group.members.get(part.id) is part:
            group.members.pop(part.id)
        if str(startup_error) in ('callback_ack_failed','admission_closed'):
            return False
        raise startup_error
    if not job.cancelled and (part is None or part.active):
        on_download=getattr(q.message,'on_download',None)
        if on_download:
            try:on_download()
            except Exception:
                ui['origin']=None
                logging.getLogger(__name__).warning('Download navigation context unavailable')
    return True


async def _shared_error(group, text):
    from src.ui.result_preview import finish_error_card
    async def deliver(part):
        ui=part.context.user_data.get('download_ui')
        if ui:await finish_error_card(part.context,ui['chat'],ui['message'],text,ui)
    await group.finish(deliver)


@observe_operation
async def _runner(
    context,
    chat_id: int,
    progress_message_id: int,
    vod_url: str,
    vod_id: str,
    fmt: str,
    user_id: int,
    operation_id: str | None = None,
):
    publication = None
    history_tasks = {}
    cancelled = False
    job = context.user_data.get('_vod_job')
    group = job.participants if job is not None else None
    ui = getattr(context, 'user_data', {}).get('download_ui')
    if ui and ui['operation'] != operation_id:
        ui = None
    try:
        from src.chat_access import start_notice, read_notice, current_head, ReadAccess
        from src.admin_access import is_owner
        authorized_previous = None
        guarded = ui is not None or job is not None
        restricted = guarded and not is_owner(user_id)
        expected = ui.get('expected_generation') if ui else getattr(job, 'expected_generation', None)
        if restricted or expected is not None:
            authorized_previous = current_head(vod_id)
        notice = None
        if expected is not None and authorized_previous != expected:
            notice = READY_UNAVAILABLE
        elif guarded:
            regenerate = ui.get('regenerate', False) if ui else bool(job.compatibility and job.compatibility[-1] == 'regeneration')
            notice = await start_notice(context, user_id, vod_id, regenerate)
        if notice:
            if job is not None:
                job.outcome = 'error'
            from src.ui.result_preview import finish_error_card
            if group is not None:
                await _shared_error(group, notice)
            else:
                await finish_error_card(context, chat_id, progress_message_id, notice, ui)
            return
        publication = results.Publication(vod_id,fmt,mode=HTML_PUBLISH_MODE,stable=True)
        if restricted or expected is not None:
            publication.authorized_previous_id = authorized_previous
        with stage('result_reserve'):
            from .handlers_state import raise_if_cancelled
            await resource_slot.blocking('html_reserve_recover', publication.reserve,
                check=lambda: (raise_if_cancelled(context, operation_id), resource_slot.check_chat()))
        meta, stats, files, html_result_ref = await download_and_send(
            context=context,
            chat_id=chat_id,
            progress_message_id=progress_message_id,
            vod_url=vod_url,
            vod_id=vod_id,
            fmt=fmt,
            operation_id=operation_id,
            publication=publication,
        )

        if fmt == "html_online" and html_result_ref:
            meta["html_url"] = html_result_ref

        publication.meta,publication.stats = meta,stats
        if html_result_ref != publication.ref:
            raise ValueError("Unexpected HTML generation reference")
        with stage('result_commit'):
            async with resource_slot.section('html_complete',
                    check=lambda: (raise_if_cancelled(context, operation_id), resource_slot.check_chat())):
                raise_if_cancelled(context, operation_id)
                job = context.user_data.get('_vod_job')
                if job is not None:
                    # Cancellation linearizes before this fence or is declined.
                    job.committing = True
                cache_id = await run_blocking(publication.complete)
            if job is not None:job.generation_committed = True
            members = group.seal() if group is not None else None
        async def save_history(owner):
            if not config.HISTORY_ENABLED:
                return None
            async def write():
                try:
                    await run_blocking(db.add_user_history, owner, cache_id)
                except Exception:
                    logging.getLogger(__name__).error('Participant history write failed')
                    return 'Не удалось сохранить историю результата. Повторите запрос позже.'
                return None
            if owner not in history_tasks:
                history_tasks[owner] = asyncio.create_task(write())
            return await asyncio.shield(history_tasks[owner])

        for part in members or ():
            if getattr(part.context, 'batch_silent', False):
                notice = await read_notice(context, part.owner, vod_id)
                part.history_failed = bool(notice or await save_history(part.owner))

        item = _make_item(meta, stats, vod_url, fmt)
        html_url = html_result_ref

        if group is not None:
            async def deliver(part):
                pctx=part.context
                record=pctx.user_data.get('download_ui')
                if record is None:return
                access = ReadAccess(pctx, part.owner, vod_id)
                notice = await access()
                if notice:
                    from src.ui.result_preview import finish_error_card
                    await finish_error_card(pctx, record['chat'], record['message'], notice, record)
                    return
                record['phase']='ready'
                await _edit_progress_message_with_card(pctx,record['chat'],record['message'],item,html_url,
                    ready=dict(id=_published_result_id(publication),vod_id=vod_id),owner_id=part.owner,
                    photo=record.get('photo',False), before_render=lambda: save_history(part.owner), access=access)
            await group.finish(deliver)
        else:
            access = ReadAccess(context, user_id, vod_id)
            notice = await access()
            if notice:
                from src.ui.result_preview import finish_error_card
                await finish_error_card(context, chat_id, progress_message_id, notice, ui)
                return
            if ui is not None:ui['phase']='ready'
            await _edit_progress_message_with_card(
                context=context,
                chat_id=chat_id,
                message_id=progress_message_id,
                item=item,
                html_url=html_url,
                ready=dict(id=_published_result_id(publication), vod_id=vod_id), owner_id=user_id,
                photo=bool(ui and ui.get('photo')), before_render=lambda: save_history(user_id), access=access,
            )

    except RuntimeError as e:
        job = context.user_data.get('_vod_job')
        if job is not None:
            job.outcome = 'cancelled' if str(e) == CANCELLED_MESSAGE else 'error'
        if job is not None:
            job.critical = str(e) not in ('CHAT_EMPTY', CANCELLED_MESSAGE)
        record_failure(e)
        await _record_generation_failure(publication,e)
        if str(e) == "CHAT_EMPTY":
            from src.ui.result_preview import finish_error_card
            if group is not None:await _shared_error(group,'ℹ️ У этого VOD нет чата')
            else:await finish_error_card(context,chat_id,progress_message_id,'ℹ️ У этого VOD нет чата',ui)
            return
        if str(e) == CANCELLED_MESSAGE:
            cancelled = True
        else:
            from src.ui.result_preview import finish_error_card
            if group is not None:await _shared_error(group,'Не удалось обработать чат VOD. Повторите попытку.')
            else:await finish_error_card(context,chat_id,progress_message_id,'Не удалось обработать чат VOD. Повторите попытку.',ui)
            raise

    except Exception as e:
        job = context.user_data.get('_vod_job')
        if job is not None:
            job.outcome = 'error'
        if job is not None:
            job.critical = not isinstance(e,TwitchAPIError) or e.status in (401,403)
        record_failure(e)
        await _record_generation_failure(publication,e)
        logging.exception("Download failed")
        if isinstance(e, TwitchAPIError):
            reason = ("Сервис отклонил запрос." if e.status in (401, 403)
                      else "Не удалось загрузить чат VOD.")
            error_text = f"{reason} Повторите попытку позже."
        elif isinstance(e, TimeoutError):
            error_text = "Время ожидания истекло. Повторите попытку позже."
        else:
            error_text = "Не удалось обработать чат VOD. Повторите попытку."
        from src.ui.result_preview import finish_error_card
        if group is not None:await _shared_error(group,error_text)
        else:await finish_error_card(context,chat_id,progress_message_id,error_text,ui)
    except BaseException as exc:
        await _record_generation_failure(publication,exc)
        raise
    finally:
        if history_tasks:
            await asyncio.gather(*history_tasks.values(), return_exceptions=True)
        completing = ()
        if group is not None:
            # Detached members own their cancellation/failed-admission UI. Do not
            # clear it underneath a concurrent restore when this worker finishes.
            completing = tuple(p for p in group.members.values() if p.active or p.restore_after_close)
            group.stop()
            await group.drain()
        close_ok = False
        try:
            try:
                if publication is not None:
                    await run_blocking(publication.close)
                close_ok = True
            finally:
                released = finish_download(context, operation_id)
                job = context.user_data.get('_vod_job')
                if job is not None:
                    job.processing_done = close_ok
                if group is not None:
                    from .handlers_channel_vods import retire_download_selection
                    for part in completing:
                        if part.context is None:continue
                        pctx=part.context
                        record=pctx.user_data.get('download_ui')
                        finish_download(pctx,operation_id)
                        if record is not None:
                            if close_ok and part.restore_after_close:
                                await part.ready.wait()
                                await _show_cancelled(pctx,record['chat'],record['message'],record)
                            else:retire_download_selection(pctx,record)
                            if pctx.user_data.get('download_ui') is record:pctx.user_data.pop('download_ui',None)
            if group is None and not cancelled and ui is not None:
                from .handlers_channel_vods import retire_download_selection
                retire_download_selection(context, ui)
            if group is None and cancelled and released:
                await _show_cancelled(context, chat_id, progress_message_id, ui)
        finally:
            if group is None and ui is not None and context.user_data.get('download_ui') is ui:
                context.user_data.pop('download_ui', None)


async def _show_cancelled(context, chat_id, message_id, ui):
    if getattr(context,'batch_silent',False):return
    from .handlers_vod_info import _diagnostic
    from src.ui.result_preview import render_card, cleanup_card
    def current():
        return ui is None or (context.user_data.get('download_ui') is ui
                and not is_busy(context))
    if not current():
        return
    try:
        if ui:
            ui['phase']='cancelled'
            from .handlers_chat import restore_cancelled_card
            if await restore_cancelled_card(context,ui):return
        shown = await render_card(context.bot, chat_id, '⚠️ Обработка чата отменена пользователем', None,
                                  message_id=message_id, current=current, file_context=context)
        await cleanup_card(context.bot, chat_id, shown)
    except Exception:
        _diagnostic('cancel_restore_failed')


def _published_result_id(publication):
    result_id = getattr(publication,'result_id',None)
    return result_id if isinstance(result_id,str) else getattr(publication,'id',None)


async def _record_generation_failure(publication,error):
    if publication is not None:
        try:
            await run_blocking(publication.fail,error)
        except Exception as exc:
            logging.getLogger(__name__).error("Could not record generation failure: %s",type(exc).__name__)


__all__ = ["pending_cancel_callback"]
