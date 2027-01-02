"""Private-chat Mini App, served on loopback by the running bot."""
import asyncio
from collections import OrderedDict
import html
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import hmac
from io import BytesIO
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

from src import config, resource_slot, video_fragments, video_range_index, video_range_parts
from src.handlers import handlers_admin
from src.twitch_api import storyboard, video_hls as hls
from src.additional_video import HiddenVod, provider
from src.twitch_api.client import TwitchAPIError, get_client_id
from src.twitch_api.meta import fetch_vod_meta
from src.ui.callbacks import CallbackReply
from src.handlers.handlers_vod_info import preview_url
from src.ui.card_images import HIDDEN, vod_image
from src.ui.result_preview import _delete, caption_fits, edit_surface, render_card, resolve_preview
from src.ui.ui_labels import STALE_ACTION_NOTICE, DOWNLOAD_FRAGMENT, CANCEL, PAUSE_VIDEO, RESUME_VIDEO
from src.ui.ui_texts import short_status_text
from src.ui.ui_keyboards import vod_link_button

HIDDEN_DOWNLOAD = DOWNLOAD_FRAGMENT
KEY = 'tdb_video_mini_app'
PATH = '/vod-fragment/'
PORT = 8766
CONTROL_PATTERN = r'^ui:vstate:(resume|abandon|release|resend|adminrelease):[0-9a-f]{32}(?::[0-9a-f]{12})?$'
CANCEL_PATTERN = r'^ui:vcancel:[0-9a-f]{32}$'
AUTH_TTL = 600
MAX_SESSIONS = 24
BUSY_CALLBACK_NOTICE = '⏳ Загрузчик сейчас занят'
MAX_WAITERS = 48
WAIT_TTL = 24 * 60 * 60
WAIT_POLL = 30
WAITING = "⏳ Сообщим, когда видеозагрузчик освободится"
WAIT_EXPIRED = 'Срок ожидания истёк. Попробуйте скачать видео снова.'
SLOT_OPEN = "Видеозагрузчик свободен. Попробуйте скачать видео."
ASSETS = Path(__file__).with_name('mini_app')
_HEX = re.compile(r'[0-9a-f]{64}')
_LAUNCH = re.compile(r'([1-9][0-9]{0,19})\.([0-9a-f]{64})')
_VODVOD_LAUNCH = re.compile(r'(vv-[0-9a-f]{32})\.([0-9a-f]{64})')
MAX_VODVOD_LAUNCHES = 64


def launch_value(token, owner, vod):
    signature = hmac.digest(token.encode(), f'tcd-video-app-v1:{owner}:{vod}'.encode(), 'sha256')
    return f'{vod}.{signature.hex()}'


def vodvod_launch_value(token, owner, key):
    signature = hmac.digest(token.encode(), f'tcd-video-vodvod-v1:{owner}:{key}'.encode(), 'sha256')
    return f'{key}.{signature.hex()}'


def button(context, owner, chat, vod_id, *, live=False):
    # The card's LIVE hint can be stale. Selection checks Twitch on opening.
    app = getattr(context, 'application', None)
    server = getattr(app, 'bot_data', {}).get(KEY)
    if (server is None or server.closing or type(chat) is not int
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
    live: bool = False
    opening: str | None = None
    source: dict | None = None

    def public(self, limit=None):
        data = dict(session=self.id, duration=self.duration, live=self.live, maxDuration=min(self.duration, limit) if limit is not None else self.duration, maxPackets=video_range_parts.PACKETS,
                    maxBytes=hls.MAX_VIDEO_BYTES, cover=preview_url(self.cover),
                    expiresIn=max(0, self.expires - int(time.time())),
                    qualities=[dict(id=i, label=q.label, bandwidth=q.bandwidth, fps=q.fps)
                               for i, q in enumerate(self.qualities)])
        data['canStoryboard'] = self.source is None
        return data


class MiniApp:
    def __init__(self, app, url):
        self.app = app
        self.url = url
        self.started_at = int(time.time())
        self.admin = handlers_admin.AdminPanel(app, url + 'admin/', authenticate, self.started_at)
        self.sessions = {}
        self.hidden_launches = OrderedDict()
        self.loading = False
        self.requests = 0
        self.closing = False
        self.job = None
        self.controls = OrderedDict()
        self.runner = None
        self.surfaces = [asyncio.Lock() for _ in range(16)]
        self.waiters = OrderedDict()
        self.wait_task = None
        self.wait_wakeup = asyncio.Event()
        self.wait_reservations = 0

    def http(self):
        server = web.Application(client_max_size=12 * 1024)
        server.router.add_get(PATH, self.page)
        server.router.add_get(PATH + 'app.js', self.page)
        server.router.add_get(PATH + 'app.css', self.page)
        server.router.add_post(PATH + 'api/data', self.api)
        server.router.add_post(PATH + 'api/submit', self.api)
        server.router.add_post(PATH + 'api/storyboard', self.api)
        server.router.add_post(PATH + 'api/notify', self.api)
        self.admin.routes(server, PATH + 'admin/')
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
        await self.admin.close()
        if self.wait_task is not None:
            self.wait_task.cancel()
            await asyncio.gather(self.wait_task, return_exceptions=True)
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
                                       "img-src https://*.cloudfront.net https://static-cdn.jtvnw.net; base-uri 'none'; form-action 'none'",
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
                                         sprites=request.path.endswith('/storyboard'),
                                         notify=request.path.endswith('/notify'))
        except (ValueError, KeyError, UnicodeError, RecursionError):
            return self.reply(400, 'Некорректный запрос.')
        except hls.VideoError as exc:
            return self.reply(422, str(exc))
        except (aiohttp.ClientError, TimeoutError, config.ConfigurationError):
            return self.reply(503, 'Не удалось получить данные видео. Повторите запрос позже.')
        except web.HTTPException:
            raise
        except Exception:
            logging.getLogger(__name__).warning('video_mini_app_request_failed')
            return self.reply(503, 'Подготовка видео временно недоступна.')
        finally:
            self.requests -= 1

    @staticmethod
    def reply(status, message, **details):
        return web.json_response({'error': message, **details}, status=status, headers={'Cache-Control': 'no-store'})

    async def handle(self, data, *, submit, sprites=False, notify=False):
        token = self.app.bot.token
        now = int(time.time())
        try:
            owner, signature, expires = authenticate(data.get('initData'), token, self.started_at, now)
            value = data.get('launch')
            match = _LAUNCH.fullmatch(value) if isinstance(value, str) else None
            identity = None
            if match:
                if not hmac.compare_digest(value, launch_value(token, owner, match[1])):
                    raise ValueError
            else:
                match = _VODVOD_LAUNCH.fullmatch(value) if isinstance(value, str) else None
                if (not match or not provider.enabled(owner)
                        or not hmac.compare_digest(value, vodvod_launch_value(token, owner, match[1]))):
                    raise ValueError
                launch_record = self.hidden_launches.get(match[1])
                if launch_record is None or launch_record[0] != owner or launch_record[1] <= now:
                    raise ValueError
                identity = launch_record[2]
                expires = min(expires, launch_record[1])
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
            return self.reply(409, 'Скачивание видео из этого окна уже запрошено.')

        if self.closing or not video_fragments.available(self.app, owner, owner):
            return self.reply(503, video_fragments.UNAVAILABLE)
        manager = video_fragments.service(self.app)
        if notify:
            return await self.subscribe(owner, manager)
        if reason := manager.status(owner):
            return self.blocked(reason, owner, manager)
        if submit:
            return await self.submit(data, owner, record, None if identity is not None else match[1])
        if sprites:
            if record is None or record.id != data.get('session'):
                return self.reply(409, 'Сессия завершена. Откройте приложение снова.')
            if identity is not None:
                return web.json_response({'storyboard': None}, headers={'Cache-Control': 'no-store'})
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
        opening = data.get('opening')
        if opening is not None and (not isinstance(opening, str) or not re.fullmatch('[0-9a-f]{32}', opening)):
            raise ValueError
        if record is None or record.live and opening != record.opening:
            if self.loading or record is None and len(self.sessions) >= MAX_SESSIONS:
                return self.reply(429, 'Повторите запрос через несколько секунд.')
            self.loading = True
            try:
                record = (await self.hidden_selection(owner, identity, expires) if identity is not None
                          else await self.selection(match[1], expires))
                if identity is not None and not provider.enabled(owner):
                    return self.reply(403, provider.UNAVAILABLE)
                record.opening = opening
                if reason := manager.status(owner):
                    return self.blocked(reason, owner, manager)
                self.sessions[key] = record
            finally:
                self.loading = False
        return web.json_response(record.public(None if identity is not None else video_fragments.free_limit(owner)), headers={'Cache-Control': 'no-store'})

    def hidden_button(self, owner, record):
        provider.require_enabled(owner)
        now = int(time.time())
        for key in [key for key, item in self.hidden_launches.items() if item[1] <= now]:
            del self.hidden_launches[key]
        key = 'vv-' + secrets.token_hex(16)
        self.hidden_launches[key] = (owner, now + AUTH_TTL, record.identity)
        if len(self.hidden_launches) > MAX_VODVOD_LAUNCHES:
            self.hidden_launches.popitem(last=False)
        return InlineKeyboardButton(HIDDEN_DOWNLOAD, web_app=WebAppInfo(
            self.url + '?vod=' + vodvod_launch_value(self.app.bot.token, owner, key)))

    async def hidden_selection(self, owner, identity, expires):
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            record, source, quality = await provider.selection(session, owner, identity)
        return Selection(secrets.token_hex(16), expires, identity.duration, [quality], None,
                         card=HiddenVod(identity, record.title).caption(), cover=None, sprites_loaded=True, source=source)

    def blocked(self, reason, owner=None, manager=None):
        if manager is not None and reason in (video_fragments.OWN_ACTIVE, video_fragments.OWN_SAVED):
            try:
                op = manager.current(owner, owner)
                if op.get('owner') == op.get('chat') == owner:
                    return self.reply(409, own_summary(op, reason == video_fragments.OWN_ACTIVE), ownVideo=True)
            except (OSError, hls.VideoError, KeyError, TypeError, ValueError):
                pass
        if reason == video_fragments.BUSY:
            if manager is None:
                return self.reply(409, reason)
            try:
                manager.current(owner, owner)
            except hls.VideoError:
                return self.reply(409, reason, canNotify=True)
            except OSError:
                pass
            return self.reply(409, reason)
        return self.reply(503 if reason in (video_fragments.UNAVAILABLE, video_fragments.MAINTENANCE) else 409, reason)

    def surface(self, owner):
        return self.surfaces[owner % len(self.surfaces)]

    def watch(self, owner, message_id, photo, key=None):
        if owner not in self.waiters and len(self.waiters) + self.wait_reservations >= MAX_WAITERS:
            return False
        self.waiters[owner] = (time.monotonic() + WAIT_TTL, message_id, photo, key)
        if self.wait_task is None or self.wait_task.done():
            self.wait_task = asyncio.create_task(self.poll_waiters(), name='tdb-video-slot-notices')
        self.wait_wakeup.set()
        return True

    async def subscribe(self, owner, manager):
        async with self.surface(owner):
            if owner in self.waiters:
                if self.waiters[owner][3] is not None:
                    return self.reply(409, video_fragments.OWN_SAVED)
                return web.json_response({'accepted': True, 'subscribed': True, 'message': WAITING})
            reason = manager.status(owner)
            if reason != video_fragments.BUSY:
                return self.blocked(reason) if reason else web.json_response({
                    'accepted': True, 'subscribed': False, 'message': SLOT_OPEN})
            if len(self.waiters) + self.wait_reservations >= MAX_WAITERS:
                return self.reply(429, 'Слишком много запросов. Попробуйте позже.')
            try:
                manager.current(owner, owner)
            except hls.VideoError:
                pass
            else:
                return self.reply(409, video_fragments.OWN_SAVED)
            self.wait_reservations += 1
            try:
                shown = await render_card(self.app.bot, owner, WAITING, None, text_only=True)
            finally:
                self.wait_reservations -= 1
            if shown is None or not self.watch(owner, shown.message_id, shown.photo):
                return self.reply(503, video_fragments.UNAVAILABLE)
            return web.json_response({'accepted': True, 'subscribed': True, 'message': WAITING})

    async def check_waiters(self):
        manager = video_fragments.service(self.app)
        attempts = 0
        for owner, record in list(self.waiters.items()):
            expires, message_id, photo, key = record
            if attempts >= 3:
                break
            async with self.surface(owner):
                if self.closing or self.waiters.get(owner) != record:
                    continue
                if expires <= time.monotonic():
                    self.waiters.pop(owner, None)
                    if key is None:
                        attempts += 1
                        try:
                            await edit_surface(self.app.bot, owner, message_id, WAIT_EXPIRED, None, photo=photo,
                                               disable_preview=True)
                        except (OSError, TimeoutError, TelegramError):
                            pass  # The card may have been deleted; never send a replacement.
                    continue
                if manager is None or manager.active or not manager.slot_ready():
                    continue
                try:
                    reason = manager.status(owner)
                    if key is None:
                        if reason is not None:
                            continue
                    else:
                        if self.controls.get(owner) != (message_id, key):
                            self.waiters.pop(owner, None)
                            continue
                        op = manager.current(owner, owner, key)
                        if reason != video_fragments.OWN_SAVED or not manager.state.can_park(op):
                            continue
                        text, keyboard, _ = saved_surface(manager, owner, op)
                    self.waiters.pop(owner, None)
                    attempts += 1
                    if key is None:
                        await render_card(self.app.bot, owner, SLOT_OPEN, None, text_only=True)
                    else:
                        await edit_surface(self.app.bot, owner, message_id, text, keyboard, photo=photo)
                except (hls.VideoError, OSError, TimeoutError, TelegramError):
                    self.waiters.pop(owner, None)  # Never retry an uncertain delivery.

    async def poll_waiters(self):
        while self.waiters and not self.closing:
            # A tracked upload wakes this task on completion. While the
            # slot is held, the only scheduled check is the next expiration.
            self.wait_wakeup.clear()
            await self.check_waiters()
            if not self.waiters:
                break
            deadline = max(1, min(item[0] for item in self.waiters.values()) - time.monotonic())
            manager = video_fragments.service(self.app)
            delay = deadline if manager is not None and manager.active else min(WAIT_POLL, deadline)
            try:
                await asyncio.wait_for(self.wait_wakeup.wait(), delay)
            except TimeoutError:
                pass

    async def selection(self, vod, expires):
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with asyncio.timeout(13):
                duration, qualities, live = await hls.qualities(session, vod, allow_live=True)
                if live:
                    slots = asyncio.Semaphore(2)

                    async def available(quality):
                        async with slots:
                            try:
                                return await self.live_manifest(session, quality, 0, None, 0)
                            except hls.VideoError:
                                return 0

                    durations = await asyncio.gather(*(available(quality) for quality in qualities))
                    qualities = [quality for quality, length in zip(qualities, durations) if length]
                    if not qualities:
                        raise hls.VideoError(video_range_index.LIVE_UNAVAILABLE)
                    duration = min(length for length in durations if length)
            cover = None
            metadata = {'length_seconds': duration}
            try:
                async with asyncio.timeout(8):
                    meta = await fetch_vod_meta(session, get_client_id(), vod)
                    metadata.update(vars(meta))
                    cover = preview_url(meta.thumbnail_preview_url) or preview_url(meta.thumbnail_full_url)
            except (TwitchAPIError, aiohttp.ClientError, TimeoutError, config.ConfigurationError):
                pass
        card = video_card(vod, metadata, live_duration=duration if live else None)
        return Selection(secrets.token_hex(16), expires, duration, qualities, None,
                         card=card, cover=cover, live=live)

    @staticmethod
    async def live_manifest(session, quality, start, end, duration):
        raw = await hls._fetch(session, quality.url, hls.MAX_PLAYLIST_BYTES)
        with BytesIO(raw) as file:
            return await resource_slot.blocking('hls_live_preview', video_range_index.parse, file,
                                                quality.url, start, end, duration, live=True, slot_timeout=.5)

    async def submit(self, data, owner, record, vod):
        if record is None or record.id != data.get('session'):
            return self.reply(409, 'Сессия завершена. Откройте приложение снова.')
        start, end, index = (data.get(name) for name in ('start', 'end', 'quality'))
        if (any(type(value) is not int for value in (start, end, index))
                or not 0 <= start < end <= record.duration
                or not 0 <= index < len(record.qualities)):
            return self.reply(400, 'Проверьте границы фрагмента и качество.')
        quality = record.qualities[index]
        manager = video_fragments.service(self.app)
        if record.source is not None and not provider.enabled(owner):
            return self.reply(403, provider.UNAVAILABLE)
        live_index = None
        if record.live:
            try:
                manager.validate_range((start, end), record.duration, video_fragments.free_limit(owner))
            except hls.VideoError as exc:
                return self.reply(409, str(exc))
            if self.loading:
                return self.reply(429, 'Повторите запрос через несколько секунд.')
            self.loading = True
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                    live_index = await self.live_manifest(session, quality, start, end, record.duration)
                if record.expires <= int(time.time()):
                    return self.reply(409, 'Сессия завершена. Откройте приложение снова.')
            finally:
                self.loading = False
        try:
            card = quality_card(record.card, quality.label)
            progress = Progress(self.app.bot, owner, record.id, card, (start, end), cover=record.cover, server=self)
            if record.source is not None:
                progress.image = HIDDEN
            video_keyboard = (None if record.source is not None else
                              InlineKeyboardMarkup([[vod_link_button(f'https://www.twitch.tv/videos/{vod}')]]))
            task = manager.start(owner, owner, (start, end), quality, progress.update, vod=vod,
                                 duration=record.duration, card=record.card,
                                 caption=progress.caption, reply_markup=video_keyboard, cover=preview_url(record.cover),
                                 **({'source': record.source} if record.source is not None else {}),
                                 **({'live_index': live_index} if live_index is not None else {}))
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
        self.waiters.pop(progress.owner, None)
        if progress.operation_id is None:
            op = getattr(video_fragments.service(self.app), 'operation', None)
            progress.operation_id = op['id'] if op else None
        self.job = (progress, task)
        if isinstance(task, asyncio.Future):
            task.add_done_callback(self.slot_released)
        self.app.create_task(progress.follow(task))

    def slot_released(self, _task):
        self.wait_wakeup.set()

    def remember(self, owner, message, operation_id):
        self.controls[owner] = (message.message_id, operation_id)
        self.controls.move_to_end(owner)
        if len(self.controls) > 128:
            self.controls.popitem(last=False)


def video_card(vod, metadata, *, live_duration=None):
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
    if live_duration is not None:
        metadata['length_seconds'] = live_duration
    # Bound raw text before formatter escaping. Keep date, statistics and
    # entire links; never truncate serialized Telegram HTML or its entities.
    for key, limit in (('channel', 120), ('title', 180)):
        value = metadata.get(key) or ''
        metadata[key] = value if len(value) <= limit else value[:limit - 1] + '…'
    def formatted():
        if stats is None:
            card = direct_information_text(metadata, vod, include_fallback_link=False)
        else:
            card = ready_offer_text(dict(ready, meta=metadata, stats=stats))
        return card if live_duration is None else card + '\n🔴 LIVE'

    card = formatted()
    if not caption_fits(card + ' ' * 440):
        # Leave room for both the interval and progress. Exceptionally long
        # serialized entities (such as repeated ampersands) need less text.
        for key, limit in (('channel', 40), ('title', 60)):
            if len(metadata[key]) > limit:
                metadata[key] = metadata[key][:limit-1] + '…'
        card = formatted()
    return card


def interval_line(start, end):
    return f'🎞️ Фрагмент <code>{hls.clock(start)} — {hls.clock(end)}</code>'


class Progress:
    def __init__(self, bot, owner, id, card, interval, *, cover=None, server=None, operation_id=None):
        self.bot, self.owner, self.id = bot, owner, id
        self.message = None
        self.photo = False
        self.card, self.interval = card, interval
        self.image = vod_image(cover)
        self.server, self.operation_id = server, operation_id
        self.text = '⏳ Подготовка видео'
        self.last_edit = 0
        self.last_stage = None
        self.primary = None
        self.background = None
        self.promoted = False
        self.update_lock = asyncio.Lock()
        self.cancel_action = InlineKeyboardButton(PAUSE_VIDEO, callback_data='ui:vcancel:' + id)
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
            return f'⏳ Получение и анализ сегментов {subject}{progress}'
        if phase == 'mux':
            return f'⚙️ Сборка {subject}'
        if phase == 'verify':
            return f'🔎 Проверка {subject}'
        if phase == 'hold':
            return f'⏳ Подготовка {subject} ждёт освобождения места'
        if phase == 'ready':
            return f'✅ Часть {number} готова к отправке'
        return f'📤 Отправка {subject} в Telegram'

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
                    self.keyboard = InlineKeyboardMarkup([[self.cancel_action]]) if can_pause else None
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
            self.text = self.stage_text(self.primary) + '\n⏸ Пауза после отправки файла'
            await self.edit(self.message_text(self.text), None)

    async def show(self):
        text = self.text
        if self.message is not None:
            await self.edit(self.message_text(text), self.keyboard)
        else:
            shown = await render_card(self.bot, self.owner, self.message_text(text), self.keyboard, self.image,
                                      disable_preview=True)
            if shown is not None:
                self.message, self.photo = shown.message, shown.photo
                if text != self.text:
                    await self.edit(self.message_text(self.text), self.keyboard)
            else:
                logging.getLogger(__name__).warning('video_progress_message_unavailable')
    def bind(self, *, stop_reason=None):
        if self.server is not None and self.operation_id and self.message is not None:
            manager = video_fragments.service(self.server.app)
            try:
                manager.bind_control(self.owner, self.operation_id, self.message.message_id, self.photo,
                                     stop_reason=stop_reason)
            except OSError:
                logging.getLogger(__name__).warning('video_control_checkpoint_unavailable')

    async def reopen(self, message, task):
        async with self.update_lock:
            if task.done():
                return False
            previous = self.message
            shown = await render_card(self.bot, self.owner, self.message_text(self.text),
                                      self.keyboard, self.image, reply_to=message, disable_preview=True)
            if shown is None:
                return previous is not None
            self.message, self.photo = shown.message, shown.photo
            self.bind()
            if previous is not None and previous.message_id != shown.message_id:
                await _delete(self.bot, self.owner, previous.message_id)
            return True

    async def follow(self, task):
        async with self.update_lock:
            await self.show()
            self.bind()
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
            result = video_fragments.PAUSED
        except Exception:
            logging.getLogger(__name__).warning('video_worker_failed')
            result = 'Подготовка видео не завершилась. Проверьте чат перед повторной попыткой.'
        if self.server is not None:
            async with self.server.surface(self.owner), self.update_lock:
                manager = video_fragments.service(self.server.app)
                try:
                    op = manager.current(self.owner, self.owner, self.operation_id)
                except (hls.VideoError, OSError):
                    op = None
                if op is not None and op['id'] == self.operation_id:
                    if self.server.job and self.server.job[0] is not self and manager.active_owner == self.owner:
                        return
                    reason = stop_reason(result)
                    current_control = self.server.controls.get(self.owner)
                    own_message = self.message is not None and current_control in (
                        None, (self.message.message_id, op['id']))
                    if own_message:
                        self.server.remember(self.owner, self.message, op['id'])
                        self.bind(stop_reason=reason)
                        message_id, photo = self.message.message_id, self.photo
                    else:
                        try:
                            manager.bind_control(self.owner, op['id'], None, False, stop_reason=reason)
                        except OSError:
                            logging.getLogger(__name__).warning('video_control_checkpoint_unavailable')
                        # /video can reopen the saved task before this follower
                        # handles the worker's result. Edit only its current card.
                        control = op.get('control') or {}
                        message_id, photo = control.get('message'), control.get('photo')
                        if message_id is None or current_control != (message_id, op['id']):
                            return
                    text, buttons, why = saved_surface(manager, self.owner, dict(op, stop_reason=reason))
                    if own_message:
                        await self.edit(text, buttons)
                    else:
                        try:
                            await edit_surface(self.bot, self.owner, message_id, text, buttons, photo=photo)
                        except (TelegramError, TimeoutError, OSError):
                            pass
                    if why == video_fragments.BUSY:
                        self.server.watch(self.owner, message_id, photo, op['id'])
                    return
                await self.edit(self.message_text(result_text(result)), None)
        elif self.message is not None:
            await self.edit(self.message_text(result_text(result)), None)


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
    async with server.surface(owner):
        await pause_operation(q, reply, owner, manager, server)


async def pause_operation(q, reply, owner, manager, server):
    progress, task = server.job
    if (progress.owner != owner or task.done() or q.data != 'ui:vcancel:' + progress.id or progress.message is None
            or getattr(q.message, 'message_id', None) != progress.message.message_id):
        return await reply.send(STALE_ACTION_NOTICE)
    if manager is None or not manager.cancel(task):
        return await reply.send('Сейчас приостановить скачивание видео нельзя')
    pausing = manager.sending
    await reply.send()
    if pausing:
        await progress.show_pause_requested(task)


def result_text(result):
    summary, separator, delivered = result.partition('\nДоставлено:')
    text = html.escape(short_status_text(summary) + separator + delivered)
    if result.startswith(('✅', '⚠️', '⏸')):
        return text
    if summary in (video_fragments.PAUSED, video_fragments.PREPARATION_STOPPED):
        return '⏸ ' + text
    return '⚠️ ' + text


def operation_actions(operation, *, can_resume=True):
    prefix = 'ui:vstate:'
    key = operation['id']
    if operation.get('closed'):
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            'Освободить видеослот', callback_data=f'{prefix}release:{key}')]])
    if operation['sending']:
        if operation.get('delivery'):
            return InlineKeyboardMarkup([[InlineKeyboardButton(CANCEL, callback_data=f'{prefix}abandon:{key}')]])
        nonce = operation['sending']['nonce']
        primary = InlineKeyboardButton('Повторить с риском дубликата', callback_data=f'{prefix}resend:{key}:{nonce}')
    else:
        primary = InlineKeyboardButton(RESUME_VIDEO, callback_data=f'{prefix}resume:{key}')
    return InlineKeyboardMarkup(([[primary]] if can_resume else []) + [[
        InlineKeyboardButton(CANCEL, callback_data=f'{prefix}abandon:{key}')]])


def stop_reason(result):
    # The card already includes the delivery summary and its own action buttons.
    result = result.split('\nДоставлено:', 1)[0]
    for suffix in ('\nСкачивание видео сохранено. Откройте /video.',
                   ' Продолжите позже через /video.',
                   ' ' + video_fragments.PAUSED):
        result = result.removesuffix(suffix)
    if result in (video_fragments.PAUSED, video_fragments.PREPARATION_STOPPED,
                  'Скачивание видео приостановлено. Продолжить можно через /video.'):
        return ''
    if result == video_fragments.UNKNOWN:
        return 'Не удалось подтвердить отправку.'
    return result


def quality_card(card, label):
    # Only the label distinguishes advertised fps from the estimator's default 60.
    match = re.fullmatch(r'([0-9]+p(?: · [0-9]+ fps)?)(?: · исходное)?', label)
    quality = match[1] if match else 'Максимальное качество'
    lines = card.split('\n')
    index = next((i + 1 for i, line in enumerate(lines) if line.startswith('🗓 ')), len(lines))
    if index == len(lines) and lines[-1].startswith('📺 '):
        index -= 1
    if index < len(lines) and lines[index].startswith('📺 '):
        lines.pop(index)
    lines.insert(index, f'📺 {quality}')
    return '\n'.join(lines)


def operation_card(operation):
    card = operation['card']
    if 'source' in operation and card.startswith('<b>VodVod · @'):
        identity = provider.source_identity(operation['source'])
        lines = card.splitlines()
        title = html.unescape(lines[1]) if len(lines) > 1 else 'Запись'
        card = HiddenVod(identity, title).caption()
    quality = operation.get('quality')
    return quality_card(card, quality[0] if quality else '')


def own_summary(op, active):
    status = 'Видео обрабатывается' if active else 'Скачивание приостановлено'
    if not active and op.get('sending'):
        status = 'Отправка не подтверждена'
    if op.get('closed'):
        status = 'Скачивание закрыто · требуется проверка'
    rows = [status]
    for line in operation_card(op).splitlines():
        if line.startswith(('🟣 ', '🎬 ', '📺 ')):
            text = html.unescape(re.sub(r'<[^>]*>', '', line))
            rows.append(text if len(text) <= 72 else text[:71] + '…')
    start, end = op['interval']
    kind = 'LIVE' if op.get('live') else 'Весь VOD' if (start, end) == (0, op['duration']) else 'Фрагмент'
    rows.append(f'{kind} · {hls.clock(start)} — {hls.clock(end)}')
    if op['confirmed']:
        rows.append(f'Отправлено частей: {len(op["confirmed"])} · до {hls.clock(Decimal(op["confirmed"][-1]["end"]))}')
    rows.append('Управление в чате по команде /video')
    return '\n'.join(rows)


def recovery_text(operation):
    sending = operation['sending']
    if sending and operation.get('delivery'):
        status = ('⚠️ Telegram не подтвердил обновление карточки. Проверьте чат. '
                  'Повтор заблокирован, чтобы не создать дубликат.')
    elif sending:
        status = ('⚠️ Сверьте чат. Если видео получено, ответьте на него командой /video. '
                  'Telegram ещё может доставить файл, даже если ответ потерян.')
        if (number := video_fragments.pending_part_number(operation)) is not None:
            status = f'Часть {number}. {status}'
        if not operation.get('closed'):
            status += (' Возможен дубликат.' if sending.get('released') else
                       ' Повтор доступен после проверки видеослота. Возможен дубликат.')
    else:
        reason = operation.get('stop_reason')
        if reason and 'source' in operation:
            reason = reason.replace('VodVod', 'сервис')
        status = f'⚠️ {short_status_text(reason)}' if reason else '⏸ Скачивание видео приостановлено'
    if operation.get('closed'):
        status += ('\nСкачивание закрыто. Видеослот остаётся защищённым до проверки отправки и диска. '
                   'Если карточка потеряна, используйте /video recover.')
    return f'{operation_card(operation)}\n\n{interval_line(*operation["interval"])}\n\n' + html.escape(
        video_fragments._note(status, operation))


def saved_surface(manager, owner, op):
    limit = video_fragments.free_limit(owner)
    restriction = video_fragments.PREMIUM_LIMIT if limit and op['interval'][1] - op['interval'][0] > limit else None
    if 'source' in op and not provider.enabled(owner):
        restriction = provider.UNAVAILABLE
    reason = manager.status(owner)
    availability = reason if reason != video_fragments.OWN_SAVED else manager.service_status()
    slot_notice = BUSY_CALLBACK_NOTICE if availability == video_fragments.BUSY else availability
    notices = [notice for notice in (slot_notice, restriction) if notice]
    text = '\n'.join([recovery_text(op), *map(html.escape, notices)])
    return text, operation_actions(op, can_resume=not notices), availability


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
    server = context.application.bot_data.get(KEY)
    if manager is None or server is None:
        return
    async with server.surface(owner):
        await open_operation(update, context, owner, manager, server)


async def open_operation(update, context, owner, manager, server):
    message = update.effective_message
    args = getattr(context, 'args', None) or []
    try:
        if args == ['resolve'] and owner == config.get_admin_user_id():
            fence = manager.state.read() if not manager.active else None
            if fence and (fence['sending'] or fence['settle_free'] is not None):
                shown = await message.reply_text(video_fragments.FENCED, reply_markup=admin_actions(fence))
                server.remember(owner, shown, fence['id'])
            else:
                await message.reply_text(BUSY_CALLBACK_NOTICE if manager.active else 'ℹ️ Защищённой отправки нет')
            return
        if args and args != ['recover']:
            return
        target = message.reply_to_message
        if not args and target and getattr(target, 'video', None):
            op = manager.own_checkpoint(owner, owner)
            if op is not None and op['sending']:
                await message.reply_text(manager.confirm(owner, owner, target))
            return
        if not args and manager.active and manager.active_owner == owner:
            if server.job and await server.job[0].reopen(message, server.job[1]):
                return
        op = manager.own_checkpoint(owner, owner)
        if not op or bool(op.get('closed')) != bool(args):
            return
        if args and not (op['sending'] or op['settle_free'] is not None):
            return
        text, keyboard, why = saved_surface(manager, owner, op)
        prior = server.controls.get(owner)
        previous_id = (prior[0] if prior and prior[1] == op['id'] else
                       (op.get('control') or {}).get('message'))
        cover = (None if 'source' in op else await resolve_preview(context, {'vod_id': op['vod'],
                        **({'thumbnail_preview_url': op['cover']} if op.get('cover') else {})}))
        shown = await render_card(context.bot, owner, text, keyboard, HIDDEN if 'source' in op else vod_image(cover),
                                  reply_to=message, disable_preview=True)
        if shown is None:
            return
        server.remember(owner, shown.message, op['id'])
        try:
            manager.bind_control(owner, op['id'], shown.message_id, shown.photo)
        except OSError:
            logging.getLogger(__name__).warning('video_control_checkpoint_unavailable')
        if previous_id and previous_id != shown.message_id:
            await _delete(context.bot, owner, previous_id)
        if why == video_fragments.BUSY:
            server.watch(owner, shown.message_id, shown.photo, op['id'])
    except (hls.VideoError, OSError) as exc:
        await message.reply_text(str(exc) if isinstance(exc, hls.VideoError) else video_fragments.UNAVAILABLE)


async def operation_callback(update, context):
    owner, manager = private_operation(update, context)
    q = update.callback_query
    reply = CallbackReply(q)
    server = context.application.bot_data.get(KEY)
    if manager is None or server is None:
        return await reply.send(STALE_ACTION_NOTICE)
    async with server.surface(owner):
        await edit_operation(q, reply, context, owner, manager, server)


async def edit_operation(q, reply, context, owner, manager, server):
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
                progress = Progress(context.bot, owner, secrets.token_hex(16), operation_card(op), op['interval'],
                                    cover=op.get('cover'), server=server, operation_id=key)
                if 'source' in op:
                    progress.image = HIDDEN
                keyboard = (None if 'source' in op else
                            InlineKeyboardMarkup([[vod_link_button(f'https://www.twitch.tv/videos/{op["vod"]}')]]))
                task = manager.resume(owner, owner, key, progress.update, progress.caption, keyboard,
                                      retry=action == 'resend')
                progress.message = q.message
                progress.photo = bool(getattr(q.message, 'photo', None))
                server.waiters.pop(owner, None)
                server.track(progress, task)
                return await reply.send()
    except (hls.VideoError, OSError) as exc:
        if not isinstance(exc, hls.VideoError):
            return await reply.send(video_fragments.UNAVAILABLE, emoji='❌')
        message = str(exc)
        if message == video_fragments.BUSY:
            return await reply.send(BUSY_CALLBACK_NOTICE)
        emoji = {
            video_fragments.OWN_ACTIVE: '⏳',
            video_fragments.MAINTENANCE: '⏳',
            video_fragments.UNAVAILABLE: '❌',
        }.get(message, '⚠️')
        return await reply.send(message[:190], emoji=emoji)
    server.controls.pop(owner, None)
    server.waiters.pop(owner, None)
    await reply.send()
    try:
        text = html.escape(status)
        if action in ('abandon', 'release'):
            text = f'{operation_card(op)}\n\n{interval_line(*op["interval"])}\n\n{text}'
        await edit_surface(context.bot, owner, q.message.message_id, text, None,
                           photo=bool(getattr(q.message, 'photo', None)), disable_preview=True)
    except (TelegramError, TimeoutError, OSError):
        pass


async def start(app):
    url = os.getenv('TCD_VIDEO_MINI_APP_URL')
    if not url:
        return
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not re.fullmatch(r'[a-zA-Z0-9.-]+', parsed.netloc)
            or parsed.path != PATH or parsed.query or parsed.fragment):
        raise config.ConfigurationError('TCD_VIDEO_MINI_APP_URL must be https://HOST/vod-fragment/')
    server = MiniApp(app, url)
    await server.start()
    app.bot_data[KEY] = server
    app.bot_data[handlers_admin.KEY] = server.admin
    if (manager := video_fragments.service(app)) is not None:
        await manager.notify_blocked()


async def stop(app):
    app.bot_data.pop(handlers_admin.KEY, None)
    server = app.bot_data.pop(KEY, None)
    if server is not None:
        await server.close()
