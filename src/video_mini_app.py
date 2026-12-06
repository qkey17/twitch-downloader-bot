"""Private-chat Mini App, served on loopback by the running bot."""
import asyncio
from collections import OrderedDict
import html
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import TelegramError

from src import config, video_fragments, video_range_parts
from src.twitch_api import storyboard, video_hls as hls
from src.twitch_api.client import TwitchAPIError, get_client_id
from src.twitch_api.meta import fetch_vod_meta
from src.ui.callbacks import CallbackReply
from src.ui.card_images import DEFAULT
from src.ui.result_preview import caption_fits, cleanup_card, edit_surface, render_card
from src.ui.ui_labels import STALE_ACTION_NOTICE, DOWNLOAD_FRAGMENT
from src.ui.ui_keyboards import cancel_button, vod_link_button
from src.ui.ui_formatters import fmt_hhmmss

KEY = 'tdb_video_mini_app'
PATH = '/vod-fragment/'
PORT = 8766
CONTROL_PATTERN = r'^ui:vstate:(resume|abandon|release|resend|adminrelease):[0-9a-f]{32}(?::[0-9a-f]{12})?$'
CANCEL_PATTERN = r'^ui:vcancel:[0-9a-f]{32}$'
AUTH_TTL = 600
MAX_SESSIONS = 24
ASSETS = Path(__file__).with_name('mini_app')
_HEX = re.compile(r'[0-9a-f]{64}')
_LAUNCH = re.compile(r'([1-9][0-9]{0,19})\.([0-9a-f]{64})')


def launch_value(token, owner, vod):
    signature = hmac.digest(token.encode(), f'tcd-video-app-v1:{owner}:{vod}'.encode(), 'sha256')
    return f'{vod}.{signature.hex()}'


def button(context, owner, chat, vod_id, *, live=False):
    app = getattr(context, 'application', None)
    server = getattr(app, 'bot_data', {}).get(KEY)
    if (live or server is None or server.closing or type(chat) is not int
            or not video_fragments.available(app, owner, chat)
            or not re.fullmatch(r'[1-9][0-9]{0,19}', str(vod_id))):
        return None
    launch = launch_value(app.bot.token, owner, vod_id)
    return InlineKeyboardButton(DOWNLOAD_FRAGMENT, web_app=WebAppInfo(server.url + '?vod=' + launch))


def authenticate(raw, token, started_at, now):
    if not isinstance(raw, str) or len(raw) > 8192:
        raise ValueError
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=24,
                      errors='strict')
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(
            not re.fullmatch(r'[a-z_]+', name) or '\n' in value or '\r' in value for name, value in pairs):
        raise ValueError
    signature = fields.pop('hash', '')
    if not _HEX.fullmatch(signature):
        raise ValueError
    check = '\n'.join(f'{key}={fields[key]}' for key in sorted(fields))
    key = hmac.digest(b'WebAppData', token.encode(), 'sha256')
    if not hmac.compare_digest(hmac.digest(key, check.encode(), 'sha256').hex(), signature):
        raise ValueError
    date = int(fields['auth_date'])
    user = json.loads(fields['user'])
    if (not isinstance(user, dict) or type(user.get('id')) is not int or not 0 < user['id'] <= 2**63 - 1
            or not started_at < date <= now + 5 or now - date >= AUTH_TTL):
        raise ValueError
    return user['id'], signature, date + AUTH_TTL


@dataclass
class Selection:
    id: str
    expires: int
    duration: int
    qualities: list
    sprites: dict | None
    accepted: tuple | None = None
    card: str = ''
    cover: str | None = None
    loading_sprites: bool = False
    sprites_loaded: bool = False

    def public(self, limit=None):
        return dict(session=self.id, duration=self.duration, maxDuration=min(self.duration, limit) if limit is not None else self.duration, maxPackets=video_range_parts.PACKETS,
                    maxBytes=hls.MAX_VIDEO_BYTES,
                    expiresIn=max(0, self.expires - int(time.time())),
                    qualities=[dict(id=i, label=q.label, bandwidth=q.bandwidth, fps=q.fps)
                               for i, q in enumerate(self.qualities)])


class MiniApp:
    def __init__(self, app, url):
        self.app = app
        self.url = url
        self.started_at = int(time.time())
        self.sessions = {}
        self.loading = False
        self.requests = 0
        self.closing = False
        self.job = None
        self.controls = OrderedDict()
        self.runner = None

    def http(self):
        server = web.Application(client_max_size=12 * 1024)
        server.router.add_get(PATH, self.page)
        server.router.add_get(PATH + 'app.js', self.page)
        server.router.add_get(PATH + 'app.css', self.page)
        server.router.add_post(PATH + 'api/data', self.api)
        server.router.add_post(PATH + 'api/submit', self.api)
        server.router.add_post(PATH + 'api/storyboard', self.api)
        return server

    async def start(self):
        server = self.http()
        self.runner = web.AppRunner(server, access_log=None, shutdown_timeout=2)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, '127.0.0.1', PORT).start()
        except BaseException:
            await self.runner.cleanup()
            raise

    async def close(self):
        self.closing = True
        if self.runner is not None:
            await self.runner.cleanup()

    async def page(self, request):
        name = request.path[len(PATH):] or 'index.tpl'
        headers = {
            'Cache-Control': 'no-store',
            'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'; script-src 'self' https://telegram.org; "
                                       "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                       "img-src https://*.cloudfront.net; base-uri 'none'; form-action 'none'",
        }
        if name == 'index.tpl':
            headers['Content-Type'] = 'text/html; charset=utf-8'
        return web.FileResponse(ASSETS / name, headers=headers)

    async def api(self, request):
        if self.requests >= 4:
            return self.reply(429, 'Повторите запрос через несколько секунд.')
        self.requests += 1
        try:
            async with asyncio.timeout(24):
                if request.content_type != 'application/json' or request.query_string:
                    raise ValueError
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError
                return await self.handle(data, submit=request.path.endswith('/submit'),
                                         sprites=request.path.endswith('/storyboard'))
        except (ValueError, KeyError, UnicodeError, RecursionError):
            return self.reply(400, 'Некорректный запрос.')
        except hls.VideoError as exc:
            return self.reply(422, str(exc))
        except (aiohttp.ClientError, TimeoutError, config.ConfigurationError):
            return self.reply(503, 'Не удалось получить данные Twitch. Повторите запрос позже.')
        except web.HTTPException:
            raise
        except Exception:
            logging.getLogger(__name__).warning('video_mini_app_request_failed')
            return self.reply(503, 'Подготовка видео временно недоступна.')
        finally:
            self.requests -= 1

    @staticmethod
    def reply(status, message):
        return web.json_response({'error': message}, status=status, headers={'Cache-Control': 'no-store'})

    async def handle(self, data, *, submit, sprites=False):
        token = self.app.bot.token
        now = int(time.time())
        try:
            owner, signature, expires = authenticate(data.get('initData'), token, self.started_at, now)
            value = data.get('launch')
            match = _LAUNCH.fullmatch(value) if isinstance(value, str) else None
            if not match or not hmac.compare_digest(value, launch_value(token, owner, match[1])):
                raise ValueError
        except (ValueError, KeyError, UnicodeError, RecursionError):
            return self.reply(403, 'Откройте приложение снова из карточки VOD в Telegram.')

        for key in [key for key, record in self.sessions.items() if record.expires <= now]:
            del self.sessions[key]
        key = (owner, signature, match[1])
        record = self.sessions.get(key)
        if submit and record is not None and record.id == data.get('session') and record.accepted is not None:
            values = tuple(data.get(field) for field in ('start','end','quality'))
            if all(type(value) is int for value in values) and record.accepted == values:
                return web.json_response({'accepted': True})
            return self.reply(409, 'Из этого окна уже принята видеозадача.')

        if self.closing or not video_fragments.available(self.app, owner, owner):
            return self.reply(503, video_fragments.UNAVAILABLE)
        manager = video_fragments.service(self.app)
        if reason := manager.status(owner):
            return self.reply(503 if reason in (video_fragments.UNAVAILABLE, video_fragments.MAINTENANCE) else 409, reason)
        if submit:
            return self.submit(data, owner, record, match[1])
        if sprites:
            if record is None or record.id != data.get('session'):
                return self.reply(409, 'Сессия завершена. Откройте приложение снова.')
            if record.loading_sprites:
                return self.reply(429, 'Кадры уже загружаются.')
            if not record.sprites_loaded:
                record.loading_sprites = True
                try:
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                        record.sprites = await storyboard.fetch_sprites(session, match[1], record.duration, record.cover)
                    record.sprites_loaded = True
                finally:
                    record.loading_sprites = False
            return web.json_response({'storyboard': record.sprites}, headers={'Cache-Control': 'no-store'})
        if record is None:
            if self.loading or len(self.sessions) >= MAX_SESSIONS:
                return self.reply(429, 'Повторите запрос через несколько секунд.')
            self.loading = True
            try:
                record = await self.selection(match[1], expires)
                if reason := manager.status(owner):
                    return self.reply(503 if reason in (video_fragments.UNAVAILABLE, video_fragments.MAINTENANCE) else 409, reason)
                self.sessions[key] = record
            finally:
                self.loading = False
        return web.json_response(record.public(video_fragments.free_limit(owner)), headers={'Cache-Control': 'no-store'})

    async def selection(self, vod, expires):
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with asyncio.timeout(13):
                duration, qualities = await hls.qualities(session, vod)
            cover = None
            metadata = {'length_seconds': duration}
            try:
                async with asyncio.timeout(8):
                    meta = await fetch_vod_meta(session, get_client_id(), vod)
                    metadata.update(vars(meta))
                    cover = meta.thumbnail_preview_url or meta.thumbnail_full_url
            except (TwitchAPIError, aiohttp.ClientError, TimeoutError, config.ConfigurationError):
                pass
        return Selection(secrets.token_hex(16), expires, duration, qualities, None,
                         card=video_card(vod, metadata), cover=cover)

    def submit(self, data, owner, record, vod):
        if record is None or record.id != data.get('session'):
            return self.reply(409, 'Сессия завершена. Откройте приложение снова.')
        start, end, index = (data.get(name) for name in ('start', 'end', 'quality'))
        if (any(type(value) is not int for value in (start, end, index))
                or not 0 <= start < end <= record.duration
                or not 0 <= index < len(record.qualities)):
            return self.reply(400, 'Проверьте границы фрагмента и качество.')
        quality = record.qualities[index]
        manager = video_fragments.service(self.app)
        try:
            progress = Progress(self.app.bot, owner, record.id, record.card, (start, end))
            video_keyboard = InlineKeyboardMarkup([[vod_link_button(f'https://www.twitch.tv/videos/{vod}')]])
            task = manager.start(owner, owner, (start, end), quality, progress.update, vod=vod,
                                 duration=record.duration, card=record.card,
                                 caption=progress.caption, reply_markup=video_keyboard)
        except hls.VideoError as exc:
            return self.reply(409, str(exc))
        except OSError:
            return self.reply(503, 'Не удалось проверить место для видео. Повторите позже.')
        # No await between starting the job and recording acceptance. Retries
        # return the same result even after the job finishes.
        record.accepted = (start, end, index)
        self.track(progress, task)
        return web.json_response({'accepted': True})

    def track(self, progress, task):
        self.controls.pop(progress.owner, None)
        self.job = (progress, task)
        self.app.create_task(progress.follow(task))

    def remember(self, owner, message, operation_id):
        self.controls[owner] = (message.message_id, operation_id)
        self.controls.move_to_end(owner)
        if len(self.controls) > 128:
            self.controls.popitem(last=False)


def video_card(vod, metadata):
    from src.database import db_results
    from src.handlers.handlers_chat import direct_information_text
    from src.ui.html_file_action import lookup
    from src.ui.ui_history import ready_offer_text

    ready = lookup(vod)
    stats = None
    if ready is not None:
        try:
            ready_meta, stats = db_results._payload(ready)
            metadata = metadata | {key: value for key, value in ready_meta.items() if value is not None}
        except (ValueError, TypeError):
            pass
    metadata = dict(metadata)
    # Bound raw text before formatter escaping. Keep date, statistics and
    # entire links; never truncate serialized Telegram HTML or its entities.
    for key, limit in (('channel', 120), ('title', 180)):
        value = metadata.get(key) or ''
        metadata[key] = value if len(value) <= limit else value[:limit - 1] + '…'
    def formatted():
        if stats is None:
            return direct_information_text(metadata, vod, include_fallback_link=False)
        return ready_offer_text(dict(ready, meta=metadata, stats=stats))

    card = formatted()
    if not caption_fits(card + ' ' * 180):
        # Leave room for both the interval and progress. Exceptionally long
        # serialized entities (such as repeated ampersands) need less text.
        for key, limit in (('channel', 40), ('title', 60)):
            if len(metadata[key]) > limit:
                metadata[key] = metadata[key][:limit-1] + '…'
        card = formatted()
    return card


def interval_line(start, end):
    return f'🎞️ Фрагмент <code>{fmt_hhmmss(int(start))} - {fmt_hhmmss(int(end))}</code>'


class Progress:
    def __init__(self, bot, owner, id, card, interval):
        self.bot, self.owner, self.id = bot, owner, id
        self.message = None
        self.photo = False
        self.card, self.interval = card, interval
        self.text = '⏳ Подготовка видео…'
        self.last_edit = 0
        self.last_stage = None
        self.primary = None
        self.background = None
        self.promoted = False
        self.update_lock = asyncio.Lock()
        self.cancel_action = cancel_button('ui:vcancel:' + id)
        self.keyboard = InlineKeyboardMarkup([[self.cancel_action]])

    def caption(self, start, end, number=None):
        suffix = f'\nЧасть {number}' if number is not None else ''
        return f'{self.card}\n\n{interval_line(start, end)}{suffix}'

    def message_text(self, status):
        return f'{self.caption(*self.interval)}\n\n{status}'

    async def edit(self, text, keyboard):
        if self.message is not None:
            try:
                await edit_surface(self.bot, self.owner, self.message.message_id, text, keyboard,
                                   photo=self.photo, allow_type_retry=False, disable_preview=True)
            except (TelegramError, TimeoutError, OSError):
                pass

    @staticmethod
    def stage_text(stage):
        phase, number, percent = stage
        subject = f'части {number}' if number is not None else 'видео'
        if phase == 'prepare':
            progress = f' · {percent}% диапазона' if percent is not None else ''
            return f'⏳ Получение и анализ сегментов {subject}{progress}.'
        if phase == 'mux':
            return f'⚙️ Сборка {subject}…'
        if phase == 'verify':
            return f'🔎 Проверка {subject}…'
        if phase == 'hold':
            return f'Подготовка {subject} ждёт освобождения места.'
        if phase == 'ready':
            return f'✅ Часть {number} готова к отправке.'
        return f'📤 Отправка {subject} в Telegram…'

    async def update(self, phase, percent, number=None, *, next_part=False, can_pause=False):
        async with self.update_lock:
            if phase == 'promote':
                self.primary = self.background or ('prepare', number, None)
                self.keyboard = InlineKeyboardMarkup([[self.cancel_action]])
                self.background = None
                self.promoted = True
            elif next_part and not self.promoted:
                self.background = (phase, number, percent)
            else:
                self.primary = (phase, number, percent)
                if phase == 'send':
                    button = InlineKeyboardButton('Приостановить', callback_data=self.cancel_action.callback_data)
                    self.keyboard = InlineKeyboardMarkup([[button]]) if can_pause else None
                    self.background = None
                elif not next_part:
                    self.keyboard = InlineKeyboardMarkup([[self.cancel_action]])
                if phase == 'send':
                    self.promoted = False
            stages = [stage for stage in (self.primary, self.background) if stage is not None]
            signature = tuple(stage[:2] for stage in stages)
            now = time.monotonic()
            if signature != self.last_stage or now - self.last_edit >= 8:
                self.text = '\n'.join(self.stage_text(stage) for stage in stages)
                self.last_edit = now
                self.last_stage = signature
                await self.edit(self.message_text(self.text), self.keyboard)

    async def show_pause_requested(self, task):
        async with self.update_lock:
            if task.done() or self.primary is None or self.primary[0] != 'send':
                return
            self.background = None
            self.keyboard = None
            self.text = self.stage_text(self.primary) + '\nПауза после отправки файла.'
            await self.edit(self.message_text(self.text), None)

    async def show(self):
        text = self.text
        if self.message is not None:
            await self.edit(self.message_text(text), self.keyboard)
        else:
            shown = await render_card(self.bot, self.owner, self.message_text(text), self.keyboard, DEFAULT,
                                      disable_preview=True)
            if shown is not None:
                self.message, self.photo = shown.message, shown.photo
                if text != self.text:
                    await self.edit(self.message_text(self.text), self.keyboard)
            else:
                logging.getLogger(__name__).warning('video_progress_message_unavailable')
    async def reopen(self, message, task):
        async with self.update_lock:
            if task.done():
                return False
            if self.message is None:
                await self.show()
                return self.message is not None
            previous = self.message
            self.message = await message.reply_text(self.message_text(self.text), parse_mode='HTML',
                                                    reply_markup=self.keyboard, disable_web_page_preview=True)
            self.photo = False
            try:
                await previous.edit_reply_markup(reply_markup=None)
            except (TelegramError, TimeoutError, OSError):
                pass
            return True

    async def follow(self, task):
        async with self.update_lock:
            await self.show()
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
            result = video_fragments.PAUSED
        except Exception:
            logging.getLogger(__name__).warning('video_worker_failed')
            result = 'Подготовка видео не завершилась. Проверьте чат перед повторной попыткой.'
        if self.message is None:
            if result not in (video_fragments.SENT, video_fragments.CANCELLED):
                await render_card(self.bot, self.owner, result_text(result), None, text_only=True)
            return
        if result == video_fragments.CANCELLED:
            await self.edit(self.message_text(f'🚫 {result}'), None)
            await asyncio.sleep(5)
        if result in (video_fragments.SENT, video_fragments.CANCELLED):
            try:
                async with asyncio.timeout(4):
                    await self.message.delete()
            except (TelegramError, TimeoutError, OSError):
                await self.edit(result, None)
        else:
            error = result_text(result)
            shown = await render_card(self.bot, self.owner, error, None,
                                      message_id=self.message.message_id, photo=self.photo, text_only=True)
            if shown is not None:
                await cleanup_card(self.bot, self.owner, shown)
            elif self.photo:
                # Keep the outcome if Telegram couldn't confirm a text replacement.
                await self.edit(error, None)


async def cancel_callback(update, context):
    q = update.callback_query
    reply = CallbackReply(q)
    server = context.application.bot_data.get(KEY)
    owner, manager = private_operation(update, context)
    chat = update.effective_chat
    if (server is None or server.job is None or type(owner) is not int
            or getattr(update.effective_user, 'id', None) != owner
            or getattr(chat, 'type', None) != 'private' or getattr(chat, 'id', None) != owner):
        return await reply.send(STALE_ACTION_NOTICE)
    progress, task = server.job
    if (progress.owner != owner or task.done() or q.data != 'ui:vcancel:' + progress.id or progress.message is None
            or getattr(q.message, 'message_id', None) != progress.message.message_id):
        return await reply.send(STALE_ACTION_NOTICE)
    if manager is None or not manager.cancel(task):
        return await reply.send('Сейчас отменить видеозадачу невозможно.')
    pausing = manager.sending
    await reply.send()
    if pausing:
        await progress.show_pause_requested(task)


def result_text(result):
    return html.escape(result) if result.startswith('✅') else '⚠️ ' + html.escape(result)


def operation_actions(operation, *, can_resume=True):
    prefix = 'ui:vstate:'
    key = operation['id']
    if operation.get('closed'):
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            'Освободить видеослот', callback_data=f'{prefix}release:{key}')]])
    if operation['sending']:
        nonce = operation['sending']['nonce']
        primary = InlineKeyboardButton('Повторить с риском дубликата', callback_data=f'{prefix}resend:{key}:{nonce}')
    else:
        primary = InlineKeyboardButton('Продолжить', callback_data=f'{prefix}resume:{key}')
    return InlineKeyboardMarkup(([[primary]] if can_resume else []) + [[
        InlineKeyboardButton('Закрыть задачу', callback_data=f'{prefix}abandon:{key}')]])


def recovery_text(operation):
    sending = operation['sending']
    if sending:
        status = ('⚠️ Сверьте чат. Если видео получено, ответьте на него командой /video. '
                  'Telegram ещё может доставить файл, даже если ответ потерян.')
        if (number := video_fragments.pending_part_number(operation)) is not None:
            status = f'Часть {number}. {status}'
        if not operation.get('closed'):
            status += (' Возможен дубликат.' if sending.get('released') else
                       ' Повтор доступен после проверки видеослота. Возможен дубликат.')
    else:
        status = '⏸ Видеозадача приостановлена.'
    if operation.get('closed'):
        status += '\nЗадача закрыта. Видеослот остаётся защищённым до проверки отправки и диска.'
    return f'{operation["card"]}\n\n{interval_line(*operation["interval"])}\n\n' + html.escape(
        video_fragments._note(status, operation))


def private_operation(update, context):
    owner = getattr(update.effective_user, 'id', None)
    chat = update.effective_chat
    if (type(owner) is int and getattr(chat, 'type', None) == 'private' and chat.id == owner):
        return owner, video_fragments.service(context.application)
    return None, None


def admin_actions(operation):
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        'Проверить и освободить слот', callback_data=f'ui:vstate:adminrelease:{operation["id"]}')]])


async def operation_command(update, context):
    owner, manager = private_operation(update, context)
    if owner is None:
        return
    message = update.effective_message
    server = context.application.bot_data.get(KEY)
    if manager is None or server is None:
        await message.reply_text(video_fragments.UNAVAILABLE)
        return
    try:
        if manager.active and manager.active_owner == owner:
            if server.job and await server.job[0].reopen(message, server.job[1]):
                return
            await message.reply_text(video_fragments.OWN_ACTIVE)
            return
        if owner == config.get_admin_user_id() and getattr(context, 'args', None) == ['resolve']:
            fence = manager.state.read() if not manager.active else None
            if fence and (fence['sending'] or fence['settle_free'] is not None):
                shown = await message.reply_text(video_fragments.FENCED, reply_markup=admin_actions(fence))
                server.remember(owner, shown, fence['id'])
            else:
                await message.reply_text(video_fragments.BUSY if manager.active else 'Защищённой отправки нет.')
            return
        target = message.reply_to_message
        if target and getattr(target, 'video', None):
            await message.reply_text(manager.confirm(owner, owner, target))
            return
        try:
            op = manager.current(owner, owner)
        except hls.VideoError:
            op = None
        reason = manager.status(owner)
        if op is not None:
            limit = video_fragments.free_limit(owner)
            restriction = video_fragments.PREMIUM_LIMIT if limit and op['interval'][1] - op['interval'][0] > limit else None
            why = restriction or (reason if reason != video_fragments.OWN_SAVED else manager.service_status())
            shown = await message.reply_text(recovery_text(op) + (f'\n{html.escape(why)}' if why else ''),
                                             parse_mode='HTML', reply_markup=operation_actions(op, can_resume=not why))
            server.remember(owner, shown, op['id'])
        elif reason == video_fragments.FENCED and owner == config.get_admin_user_id():
            fence = manager.state.read()
            shown = await message.reply_text(reason, reply_markup=admin_actions(fence))
            server.remember(owner, shown, fence['id'])
        else:
            await message.reply_text(reason or video_fragments.INTRO)
    except (hls.VideoError, OSError) as exc:
        await message.reply_text(str(exc) if isinstance(exc, hls.VideoError) else video_fragments.UNAVAILABLE)


async def operation_callback(update, context):
    owner, manager = private_operation(update, context)
    q = update.callback_query
    reply = CallbackReply(q)
    server = context.application.bot_data.get(KEY)
    if manager is None or server is None:
        return await reply.send(STALE_ACTION_NOTICE)
    _, _, action, key, *suffix = q.data.split(':')
    if server.controls.get(owner) != (getattr(q.message,'message_id',None), key):
        return await reply.send(STALE_ACTION_NOTICE)
    if action != 'resend' and suffix:
        return await reply.send(STALE_ACTION_NOTICE)
    try:
        if action == 'adminrelease':
            status = await manager.release(owner, owner, key, admin=True)
        else:
            op = manager.current(owner, owner, key)
            if action == 'abandon':
                status = manager.abandon(owner, owner, key)
            elif action == 'release':
                status = await manager.release(owner, owner, key)
            else:
                if action == 'resend' and (op['sending'] is None or suffix != [op['sending']['nonce']]):
                    return await reply.send(STALE_ACTION_NOTICE)
                progress = Progress(context.bot, owner, secrets.token_hex(16), op['card'], op['interval'])
                keyboard = InlineKeyboardMarkup([[vod_link_button(f'https://www.twitch.tv/videos/{op["vod"]}')]])
                task = manager.resume(owner, owner, key, progress.update, progress.caption, keyboard,
                                      retry=action == 'resend')
                progress.message = q.message
                server.track(progress, task)
                return await reply.send()
    except (hls.VideoError, OSError) as exc:
        return await reply.send(str(exc)[:190] if isinstance(exc, hls.VideoError) else video_fragments.UNAVAILABLE)
    server.controls.pop(owner, None)
    await reply.send()
    try:
        await q.edit_message_text(status)
    except (TelegramError, TimeoutError, OSError):
        pass


async def start(app):
    url = os.getenv('TCD_VIDEO_MINI_APP_URL')
    if not url or video_fragments.service(app) is None:
        return
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not re.fullmatch(r'[a-zA-Z0-9.-]+', parsed.netloc)
            or parsed.path != PATH or parsed.query or parsed.fragment):
        raise config.ConfigurationError('TCD_VIDEO_MINI_APP_URL must be https://HOST/vod-fragment/')
    server = MiniApp(app, url)
    await server.start()
    app.bot_data[KEY] = server
    await video_fragments.service(app).notify_blocked()


async def stop(app):
    server = app.bot_data.pop(KEY, None)
    if server is not None:
        await server.close()
