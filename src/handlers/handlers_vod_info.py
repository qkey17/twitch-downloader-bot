"""One active list or information card per bounded browser session."""
from src.ui.card_context import callback_context
import asyncio
import logging
import re
import secrets
from urllib.parse import urlsplit
from dataclasses import dataclass
from telegram import InlineKeyboardMarkup, InlineKeyboardButton
from src import additional_video
from src.vod_list import callback
from src.ui.live_status import LIVE, observe, lines
from src.live_capture import generation_capture
from src.ui.html_file_action import lookup
from src.channel_browser import VodSelection
from src.ui.ui_channel_vods import _duration
from src.ui.ui_formatters import vod_metadata_text
from .handlers_state import input_busy as is_busy, is_globally_busy
from src.ui.callbacks import CallbackReply
from src.ui.ui_labels import STALE_ACTION_NOTICE, PROCESSING_NOTICE
from src.ui.ui_keyboards import back_to_list_button, chat_link_button, create_chat_button


_ACTION = re.compile(r'ui:vi:([0-9a-f]{16}):([0-9a-f]{16}):(process|back|video)')


def _diagnostic(category):
    # Fixed internal categories only; never URLs, IDs or exception contents.
    try:
        logging.getLogger(__name__).info('vod_preview category=%s', category)
    except Exception:
        pass


def _placeholder(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (url.scheme == 'https' and url.netloc == 'vod-secure.twitch.tv'
            and re.fullmatch(r'/_404/404_processing_(?:%\{width\}|\{width\}|[0-9]+)x(?:%\{height\}|\{height\}|[0-9]+)\.png', url.path) is not None
            and not url.query and not url.fragment)


@dataclass
class InfoCard:
    message: object
    photo: bool
    nonce: str
    revision: int
    index: int
    expires: float
    text: str
    keyboard: object
    preview: str | None


def preview_url(value):
    """No app-side fetch. Only the fixed Twitch CDN without redirect parameters."""
    if not isinstance(value, str) or len(value) > 1024:
        return None
    value = value.replace('%{width}', '720').replace('%{height}', '405')
    value = value.replace('{width}', '720').replace('{height}', '405')
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (url.scheme != 'https' or url.netloc != 'static-cdn.jtvnw.net' or url.query or url.fragment
            or not url.path.startswith('/cf_vods/') or '..' in url.path.split('/')
            or not re.fullmatch(r'/[A-Za-z0-9_./-]+\.(?:jpe?g|png)', url.path)):
        return None
    return value


def take_info(session):
    """Consume actions synchronously; the selecting request owns cleanup now."""
    card = getattr(session, 'info_card', None)
    if card is not None:
        card.nonce = ''
        session.info_card = None
    return card


async def close_info(session, card=None):
    card = card if card is not None else getattr(session, 'info_card', None)
    # An inline card can already be the new list/progress at this exact ID.
    # Only the still-owned info surface may have its obsolete keyboard cleared.
    if card is None or getattr(session, 'info_card', None) is not card:
        return True
    take_info(session)
    try:
        async with asyncio.timeout(5):
            await card.message.edit_reply_markup(reply_markup=None)
    except Exception:
        return False
    return True


def information_text(channel, title, duration, created_at, *, is_live=False, ready=None):
    """Shared Telegram information layout; caller supplies known values only."""
    return (vod_metadata_text(channel, title, duration, created_at)
            + ('\n'+LIVE if is_live is True else '')
            + lines({'captured_during_live': generation_capture(ready)}, ready=bool(ready)))


PREMIUM_NOTICE = '⭐️ Скачивание скрытых записей доступно с Premium.'


def _archive_rows(ready):
    from .handlers_vod import _html_button_url
    url = _html_button_url(ready['html_ref'])
    return [[chat_link_button(url)]] if url else []


async def hidden_card(context, session, source, item, nonce, *, delivery=None):
    from src import video_fragments, video_mini_app
    from src.ui.card_images import HIDDEN
    app = getattr(context, 'application', None)
    server = getattr(app, 'bot_data', {}).get(video_mini_app.KEY)
    owner = session.owner_id
    prefix = f'ui:vi:{session.token}:{nonce}:'
    action = InlineKeyboardButton(video_mini_app.HIDDEN_DOWNLOAD, callback_data=prefix + 'video')
    image = HIDDEN
    if (server and not server.closing and video_fragments.available(app, owner, source.chat_id)
            and additional_video.provider.enabled(owner)):
        preview = await additional_video.preview(owner, item)
        if not server.closing and additional_video.provider.enabled(owner):
            action = server.hidden_button(owner, item)
            image = preview or HIDDEN
    text = item.caption(session.channel.display_name[:80])
    keyboard = InlineKeyboardMarkup([[action], [back_to_list_button(prefix + 'back')]])
    if item.archive_id:
        from src.channel_archive import ARCHIVE, saved_vod
        from src.ui.vod_card_actions import vod_actions
        # The archive can disappear or change while the preview is loading.
        ready = lookup(item.archive_id)
        saved = saved_vod(ready, session.channel.id) if ready else None
        from src.chat_access import ReadAccess
        access = ReadAccess(context, owner, item.archive_id, channel_id=session.channel.id)
        if (saved and saved.id == item.archive_id and item.matches_archive(saved) and not await access()):
            if delivery is not None:
                def fallback(_notice):
                    video_action = InlineKeyboardButton(video_mini_app.HIDDEN_DOWNLOAD, callback_data=prefix + 'video')
                    return item.caption(session.channel.display_name[:80]), InlineKeyboardMarkup([[video_action], [back_to_list_button(prefix + 'back')]]), HIDDEN
                delivery.update(access=access, fallback=fallback)
            text += lines({'captured_during_live': generation_capture(ready)}, ready=True) + '\n' + ARCHIVE
            keyboard = InlineKeyboardMarkup(_archive_rows(ready) + list(keyboard.inline_keyboard))
            keyboard = vod_actions(context, owner, source.chat_id, keyboard, ready=ready)
    return text, keyboard, image


async def show_info(browser, session, source, request, *, bot, context=None):
    """Render image, caption and actions atomically under the caller's UI lock."""
    from src.ui.result_preview import render_card
    previous = browser._view(session)
    if not browser.is_current(request.view):
        return None
    if session.revision == 999999999:
        browser.retire(request.view)
        return None
    session.revision += 1  # Dates/Back from the source screen are now obsolete.
    view = browser._view(session)
    vod = view.items[request.index]
    nonce = secrets.token_hex(8)
    delivery = {}
    try:
        if isinstance(vod, additional_video.HiddenVod):
            thumbnail = None
            text, keyboard, image = await hidden_card(context, session, source, vod, nonce, delivery=delivery)
        else:
            archived = vod.id in view.archived_ids
            ready = lookup(vod.id)
            title, duration, thumbnail = vod.details()
            created_at = vod.created_at
            from src.chat_access import ReadAccess
            access = ReadAccess(context, session.owner_id, vod.id, channel_id=session.channel.id) if ready else None
            notice = await access() if access else None
            if notice:
                ready = None
            if archived and ready:
                from src.channel_archive import saved_vod
                selected = saved_vod(ready, session.channel.id)
                if selected is None:
                    ready = None
                else:
                    title, duration, thumbnail = selected.title, selected.duration, selected.thumbnail_url
                    created_at = selected.created_at
            live_state = None if archived else await observe(context, vod.id, dict(id=vod.id, type='archive', user_id=session.channel.id, stream_id=vod.stream_id))
            is_live = bool(lines({'live_state': live_state}))
            text = information_text(view.channel.display_name[:80], title, _duration(duration), created_at,
                                    is_live=is_live, ready=ready)
            keyboard = InlineKeyboardMarkup([
                [create_chat_button(f'ui:vi:{session.token}:{nonce}:process')],
                [back_to_list_button(f'ui:vi:{session.token}:{nonce}:back')]])
            if archived:
                from src.channel_archive import ARCHIVE
                from src.ui.ui_labels import READY_UNAVAILABLE
                back = keyboard.inline_keyboard[-1][0]
                if ready:
                    text += '\n'+ARCHIVE
                    keyboard = InlineKeyboardMarkup(_archive_rows(ready) + [[back]])
                else:
                    text = notice or READY_UNAVAILABLE
                    thumbnail = None
                    keyboard = InlineKeyboardMarkup([[back]])
            if notice and not archived:
                text = notice
                keyboard = InlineKeyboardMarkup([keyboard.inline_keyboard[-1]])
            from src.ui.vod_card_actions import vod_actions
            keyboard = vod_actions(context, session.owner_id, source.chat_id, keyboard,
                                   fragment_vod_id=vod.id if not archived and (ready is None or is_live) else None,
                                   ready=ready if archived else None,
                                   live=is_live)
            from src.ui.card_images import vod_image
            image=vod_image(thumbnail,live=vod.id in view.live_vod_ids)
            if ready and access:
                def fallback(notice):
                    keys = InlineKeyboardMarkup([[back_to_list_button(f'ui:vi:{session.token}:{nonce}:back')]])
                    if not archived:
                        keys = vod_actions(context, session.owner_id, source.chat_id, keys, fragment_vod_id=vod.id, live=is_live)
                    return notice, keys, None
                delivery.update(access=access, fallback=fallback)
        def denied_card(notice):
            return delivery['fallback'](notice)
        shown = await render_card(bot, source.chat_id, text, keyboard,image,
                                  message_id=session.message_id, photo=getattr(session, 'photo', False),
                                  current=lambda: browser.is_current(view),file_context=context,
                                  authorize=delivery.get('access'), denied_card=denied_card if delivery else None)
    except BaseException:
        if browser.is_current(view):
            session.revision = previous.revision
        raise
    if shown is None:
        if browser.is_current(view):
            session.revision = previous.revision
        return None
    if getattr(shown, 'denial', None):
        text, keyboard, _ = denied_card(shown.denial)
        thumbnail = None
    take_info(session)
    session.message_id, session.photo = shown.message_id, shown.photo
    session.list_render = None
    session.info_card = InfoCard(shown.message or source, shown.photo, nonce, view.revision, request.index,
                                 session.expires, text, keyboard, thumbnail)
    return shown


@callback_context
async def info_callback(update, context):
    from .handlers_channel_vods import (get_channel_browser, _ui_lock,
                                        _consume_selection, _prepare_selection)
    q = update.callback_query
    reply = CallbackReply(q)
    match = _ACTION.fullmatch(q.data or '')
    browser = get_channel_browser(context.application)
    browser._prune()
    session = browser._sessions.get(match[1]) if match else None
    if session is None or session.owner_id != update.effective_user.id or q.message is None:
        await reply.send(STALE_ACTION_NOTICE)
        return
    def valid_card():
        card = getattr(session, 'info_card', None)
        return (browser._live(session) and card is not None and card.nonce == match[2]
                and card.revision == session.revision and card.expires > browser.clock()
                and not getattr(session, 'list_selected', False)
                and (q.message.chat_id, q.message.message_id) == (session.chat_id, session.message_id)
                and session.message_id == card.message.message_id)
    if not valid_card():
        await reply.send(STALE_ACTION_NOTICE)
        return
    view = browser._view(session)
    item = view.items[session.info_card.index]
    if match[3] == 'video':
        from src import video_fragments
        if not isinstance(item, additional_video.HiddenVod):
            return await reply.send(STALE_ACTION_NOTICE)
        if not additional_video.provider.configured() or additional_video.provider.enabled(session.owner_id):
            return await reply.send(video_fragments.UNAVAILABLE)
        return await reply.send(PREMIUM_NOTICE)
    if match[3] == 'process' and isinstance(item, additional_video.HiddenVod):
        return await reply.send(STALE_ACTION_NOTICE)
    if match[3] == 'process' and item.id in view.archived_ids:
        await reply.send(STALE_ACTION_NOTICE)
        return
    from .handlers_vod import vod_conflict
    if match[3] == 'process' and vod_conflict(context, item.id):
        from src.ui.ui_labels import VOD_BUSY_NOTICE
        await reply.send(VOD_BUSY_NOTICE)
        return
    if match[3] == 'process' and (is_busy(context) or is_globally_busy(context, item.id)):
        await reply.send(PROCESSING_NOTICE)
        return
    if not await reply.send():
        return
    from .handlers_channel_vods import _render_list
    from src.ui.result_preview import render_card, cleanup_card
    replaced = None
    try:
        async with _ui_lock(session):
            if not valid_card():
                return
            card = session.info_card
            if match[3] == 'back':
                previous = browser._view(session)
                view = await browser.handle_callback(context.application.bot_data['aiohttp'], session.owner_id,
                    callback(previous, 'back'), session.chat_id, session.message_id)
                try:
                    replaced = await _render_list(card.message, view, session, bot=context.bot,context=context,
                                                  current=lambda: browser.is_current(view))
                except BaseException:
                    if browser.is_current(view):
                        session.revision = previous.revision
                    raise
                if replaced is None:
                    if browser.is_current(view):
                        session.revision=previous.revision
                    return
                take_info(session)
                return
            if is_busy(context) or is_globally_busy(context, browser._view(session).items[card.index].id):
                return
            source = card.message
            result = await browser.handle_callback(context.application.bot_data['aiohttp'], session.owner_id,
                callback(browser._view(session), 'select', card.index), session.chat_id, session.message_id)
            if not isinstance(result, VodSelection):
                return
            card = _consume_selection(session)
        await _prepare_selection(q, source, context, browser, session, result, card, reply=reply)
    finally:
        await cleanup_card(context.bot, session.chat_id, replaced)
