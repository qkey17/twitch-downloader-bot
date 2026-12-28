from src.ui.card_context import callback_context
from telegram.ext import ContextTypes
from src.database import database as db
import json
import secrets
from src.ui.ui_history import build_history_card
from src.ui.ui_labels import READY_UNAVAILABLE
from src.html_publisher import is_local_html_reference, local_published_html_status
from src.ui.result_preview import send_card
from src.ui.callbacks import CallbackReply
from src.ui.ui_labels import STALE_ACTION_NOTICE
from src.history.history_callbacks import (
    _answer_if_history_disabled, _history_id_from_callback, _reply_history_not_found,
)


async def _send_file_card(context, chat_id, text, keyboard, item, owner, *, message_id=None, photo=False, access=None, denied_markup=None):
    from src.ui.card_context import for_message,bind
    from src.chat_access import ReadAccess
    access = access or ReadAccess(context, owner, item.get('vod_id') or str(item.get('vod_url') or '').rsplit('/', 1)[-1])
    data = getattr(context, 'user_data', None)
    if data is None:  # Legacy internal caller, no persistent UI context.
        await send_card(context, chat_id, text, keyboard, item, authorize=access, denied_markup=denied_markup)
        return
    if message_id is None:
        context=for_message(context,owner,chat_id,-secrets.randbits(63),fresh=True)
    data=context.user_data
    state = data.get('history_view') if message_id is not None else None
    request = object()
    if state is not None:state['request'] = request
    record = dict(chat=chat_id, owner=owner, history_id=item.get('history_id'), message_id=message_id)
    data['history_file_card'] = record
    from src.ui.vod_card_actions import vod_actions
    keyboard = vod_actions(context, owner, chat_id, keyboard, ready=item.get('ready_result'))
    def sent(message_id):
        record.update(message_id=message_id)
        bind(context,chat_id,message_id)
        if state is not None:state['message_id'] = message_id
    shown = await send_card(context, chat_id, text, keyboard, item,
                    current=lambda: (data.get('history_file_card') is record
                        and (state is None or (data.get('history_view') is state and state['request'] is request))),
                    on_sent=sent,message_id=message_id,photo=photo,ui_lock=state['lock'] if state else None, authorize=access, denied_markup=denied_markup)
    if shown is not None and getattr(shown, 'denial', None) and data.get('history_file_card') is record:
        data.pop('history_file_card', None)
        if state is not None and state['request'] is request:state['history_id'] = None


async def send_cached_files(context, chat_id: int, files: list[dict], *, access=None):
    for f in files:
        if access is not None and (notice := await access()):
            return notice
        await context.bot.send_document(
            chat_id=chat_id,
            document=f["file_id"],
            filename=f.get("file_name"),
        )


@callback_context
async def history_files_callback(update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if await _answer_if_history_disabled(q):
        return
    reply = CallbackReply(q)
    data = q.data or ""
    if not data.startswith("ui:histfiles:"):
        return

    history_id = _history_id_from_callback(data, "ui:histfiles:")
    if history_id is None or q.message is None:
        await _reply_history_not_found(update, context)
        return

    hist = db.get_history_entry_for_user(update.effective_user.id, history_id)
    if not hist:
        await _reply_history_not_found(update, context)
        return

    vod_id = hist["vod_id"]
    from .history_view import _current_message
    if not _current_message(context, q.message, update.effective_user.id, history_id, query=q):
        await reply.send(STALE_ACTION_NOTICE)
        return
    from src.chat_access import ReadAccess
    access = ReadAccess(context, update.effective_user.id, vod_id)
    notice = await access()
    if notice:
        await reply.send(notice)
        return
    if not _current_message(context, q.message, update.effective_user.id, history_id, query=q):
        return
    from telegram import InlineKeyboardMarkup
    from src.ui.ui_constants import CB_HIST_PAGE, CB_NOOP
    original = getattr(q.message, 'reply_markup', None)
    nav = [[button for button in row if (button.callback_data or '').startswith(CB_HIST_PAGE)
            or button.callback_data == CB_NOOP] for row in original.inline_keyboard] if original else []
    denied_markup = InlineKeyboardMarkup([row for row in nav if row]) if any(nav) else None
    fmt = hist["fmt"]
    cached = db.get_cache(vod_id, fmt)

    # Готовим данные карточки
    meta_raw = cached.get("meta") if cached else None
    stats_raw = cached.get("stats") if cached else None

    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else (meta_raw or {})
    stats = json.loads(stats_raw) if isinstance(stats_raw, str) else (stats_raw or {})

    item = {
        "channel": meta.get("channel") or hist.get("channel"),
        "title": meta.get("title") or hist.get("title"),
        "created_at": meta.get("created_at") or hist.get("created_at"),
        "length_seconds": meta.get("length_seconds") or hist.get("length_seconds"),
        "messages": stats.get("messages") or hist.get("messages"),
        "unique_users": stats.get("unique_users") or hist.get("unique_users"),
        "vod_url": hist.get("vod_url"),
        "fmt": fmt,
        "html_url": (cached.get("html_url") if cached else None),
        "history_id": hist.get("history_id"),
    }

    # HTML online — вместо "Открыть HTML:" показываем карточку с кнопкой
    if fmt == "html_online":
        from src.database.db_results import get_ready_result
        try:
            ready = get_ready_result(vod_id)
        except ValueError:
            ready = None
        if not ready:
            await reply.send(READY_UNAVAILABLE)
            return
        item["html_url"] = ready["html_ref"]
        item['ready_result'] = ready
        from src.live_capture import generation_capture
        item['captured_during_live'] = generation_capture(ready)
        for key in ('thumbnail_preview_url', 'thumbnail_url'):
            if key in ready.get('meta', {}):
                item[key] = ready['meta'][key]
        html_url = item.get("html_url")
        is_local = is_local_html_reference(html_url)
        if is_local and local_published_html_status(html_url) is not True:
            await reply.send(READY_UNAVAILABLE)
            return

        from src.ui.live_status import observe
        item['live_state'] = await observe(context,vod_id)
        notice = await access()
        if notice:
            await reply.send(notice)
            return
        text, keyboard = build_history_card(item)

        if not await reply.send():
            return
        if not _current_message(context, q.message, update.effective_user.id, history_id, query=q):
            return
        await _send_file_card(context, q.message.chat_id, text, keyboard, item, update.effective_user.id,
                              message_id=q.message.message_id,photo=bool(getattr(q.message,'photo',False)), access=access, denied_markup=denied_markup)
        return

    # Остальные форматы — нужны файлы
    if not cached or not cached.get("files"):
        await reply.send("Файлы не найдены")
        return

    # Сначала отправляем файлы
    if not await reply.send():
        return
    if not _current_message(context, q.message, update.effective_user.id, history_id, query=q):
        return
    notice = await send_cached_files(context, q.message.chat_id, cached["files"], access=access)
    if notice:
        await context.bot.send_message(chat_id=q.message.chat_id, text=notice)
        return

    text, keyboard = build_history_card(item, files_delivered=True)
    await _send_file_card(context, q.message.chat_id, text, keyboard, item, update.effective_user.id,
                          message_id=q.message.message_id, photo=bool(getattr(q.message, 'photo', False)), access=access, denied_markup=denied_markup)
