"""Temporary Telegram dialog for selecting a clip; the VOD card stays in place."""
import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import re
import secrets
import time

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from src.database.db_results import normalize_vod_id
from src.twitch_api import video_hls as hls
from src.ui.callbacks import CallbackReply
from src.ui.ui_labels import STALE_ACTION_NOTICE
from src.video_fragments import available, service

PREFIX = 'ui:video:'
LABEL = 'Скачать фрагмент'
_DIALOG = 'tdb_video_dialog'
_TTL = 600


@dataclass
class Dialog:
    vod_id: str
    chat: int
    nonce: str
    expires: float
    message: int | None = None
    phase: str = 'input'
    interval: tuple | None = None
    qualities: tuple = ()
    task: asyncio.Task | None = None


def _sign(bot, chat, vod_id):
    return hmac.new(bot.token.encode(), f'tcd-video-v1:{chat}:{vod_id}'.encode(),
                    hashlib.sha256).hexdigest()[:24]


def button(context, owner, chat, vod_id, *, live=False):
    if live or not available(getattr(context, 'application', None), owner, chat):
        return None
    try:
        vod_id = normalize_vod_id(vod_id)
        tag = _sign(context.bot, chat, vod_id)
    except (TypeError, ValueError, AttributeError):
        return None
    return InlineKeyboardButton(LABEL, callback_data=f'{PREFIX}open:{vod_id}:{tag}')


def _authorized(update, context):
    chat = getattr(update, 'effective_chat', None)
    user = getattr(update, 'effective_user', None)
    owner = getattr(user, 'id', None)
    chat_id = getattr(chat, 'id', None)
    # Fail closed for incomplete Telegram updates before checking capabilities.
    if (getattr(chat, 'type', None) != 'private' or type(owner) is not int
            or type(chat_id) is not int or owner != chat_id):
        return False
    return available(getattr(context, 'application', None), owner, chat_id)


def _keyboard(state, choices=False, *, cancel=False):
    rows = []
    if choices:
        start, end = state.interval
        for i, quality in enumerate(state.qualities):
            size = f'{max(1, round(quality.estimate(end-start) / 1024**2))} МиБ'
            rows.append([InlineKeyboardButton(f'{quality.label} · ≈ {size}',
                        callback_data=f'{PREFIX}{state.nonce}:{i}')])
    rows.append([InlineKeyboardButton('Отменить' if cancel else 'К карточке',
                callback_data=f'{PREFIX}{state.nonce}:back')])
    return InlineKeyboardMarkup(rows)


def _current(context, state):
    return context.application.bot_data.get(_DIALOG) is state


async def _edit(context, state, text, keyboard=None):
    if not _current(context, state):
        return
    try:
        async with asyncio.timeout(4):
            await context.bot.edit_message_text(chat_id=state.chat, message_id=state.message,
                                                text=text, reply_markup=keyboard)
    except (TelegramError, TimeoutError):
        pass


async def consume_interval(update, context):
    """Return False outside the owner's pending range prompt."""
    if not _authorized(update, context):
        return False
    state = context.application.bot_data.get(_DIALOG)
    if state is None or state.message is None or state.phase not in ('input', 'loading'):
        return False
    if time.monotonic() >= state.expires:
        context.application.bot_data.pop(_DIALOG, None)
        return False
    if state.phase == 'loading':
        return True
    try:
        interval = hls.parse_interval(update.message.text or '')
    except hls.VideoError as exc:
        await update.message.reply_text(str(exc))
        return True
    state.phase = 'loading'
    try:
        async with asyncio.timeout(40), aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            duration, options = await hls.qualities(session, state.vod_id)
        if interval[1] > duration:
            raise hls.VideoError(f'Конец интервала выходит за длительность VOD ({hls.clock(duration)}).')
        options = tuple(q for q in options if q.estimate(interval[1]-interval[0]) <= hls.MAX_VIDEO_BYTES)
        if not options:
            raise hls.VideoError('Выберите меньший интервал: все дорожки превышают лимит размера.')
    except (hls.VideoError, TimeoutError) as exc:
        if _current(context, state):
            state.phase = 'input'
            await update.message.reply_text(str(exc) or 'Не удалось получить доступные качества.')
        return True
    if _current(context, state):
        state.interval, state.qualities, state.phase = interval, options, 'choose'
        await _edit(context, state, 'Выберите качество видео.', _keyboard(state, choices=True))
    return True


async def video_callback(update, context):
    q = update.callback_query
    reply = CallbackReply(q)
    data = q.data or ''
    message = q.message
    sender = getattr(message, 'from_user', None)
    markup = getattr(message, 'reply_markup', None)
    if (not _authorized(update, context) or getattr(sender, 'id', None) != context.bot.id
            or not any(b.callback_data == data for row in (markup.inline_keyboard if markup else ()) for b in row)):
        return await reply.send(STALE_ACTION_NOTICE)
    args = data[len(PREFIX):]
    manager = service(context.application)
    bot_data = context.application.bot_data
    state = bot_data.get(_DIALOG)
    opening = re.fullmatch(r'open:([1-9][0-9]{0,19}):([0-9a-f]{24})', args)
    if opening:
        if not hmac.compare_digest(opening[2], _sign(context.bot, message.chat_id, opening[1])):
            return await reply.send(STALE_ACTION_NOTICE)
        if manager.active:
            return await reply.send('Подготовка видео уже выполняется.')
        if state is not None and state.phase == 'loading' and time.monotonic() < state.expires:
            return await reply.send('Дождитесь получения списка качеств.')
        state = Dialog(opening[1], message.chat_id, secrets.token_hex(8), time.monotonic() + _TTL)
        bot_data[_DIALOG] = state
        if await reply.send():
            sent = await message.reply_text('Введите начало и конец: ЧЧ:ММ:СС — ЧЧ:ММ:СС.',
                                            do_quote=True, reply_markup=_keyboard(state))
            state.message = sent.message_id
        return
    action = re.fullmatch(r'([0-9a-f]{16}):(back|[0-9]{1,2})', args)
    if (not action or state is None or action[1] != state.nonce or state.message != message.message_id
            or (state.task is None and time.monotonic() >= state.expires)):
        return await reply.send(STALE_ACTION_NOTICE)
    if action[2] == 'back':
        if state.task is not None:
            manager.cancel(state.task)
            return await reply.send('Отменяем операцию.')
        bot_data.pop(_DIALOG, None)
        await reply.send()
        try:
            await message.delete()
        except TelegramError:
            pass
        return
    index = int(action[2])
    if state.phase != 'choose' or index >= len(state.qualities):
        return await reply.send(STALE_ACTION_NOTICE)

    last = 0.0
    async def progress(phase, percent):
        nonlocal last
        if phase == 'send':
            await _edit(context, state, 'Отправка видео в Telegram…', _keyboard(state, cancel=True))
        elif time.monotonic() - last >= 8:
            last = time.monotonic()
            await _edit(context, state, f'Подготовка видео: {percent}%.', _keyboard(state, cancel=True))

    try:
        task = manager.start(update.effective_user.id, message.chat_id, state.interval,
                             state.qualities[index], progress)
    except hls.VideoError as exc:
        return await reply.send(str(exc))
    state.task, state.phase = task, 'running'
    last = time.monotonic()
    await reply.send()
    await _edit(context, state, 'Подготовка видео…', _keyboard(state, cancel=True))
    try:
        text = await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
        text = 'Подготовка видео отменена.'
    if _current(context, state):
        await _edit(context, state, text)
        if _current(context, state):
            bot_data.pop(_DIALOG, None)
