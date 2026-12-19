"""The owner's Telegram card and private Premium Mini App."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import time

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import RetryAfter, TelegramError
from src.telegram_private import retry_seconds

from src import admin_batch, admin_operations, config
from src.twitch_api import videos
from src.twitch_api.client import TwitchAPIError
from tools import html_protection
from src.database import db_privileges, db_telegram
from src.ui.callbacks import CallbackReply
from src.ui.ui_labels import STALE_ACTION_NOTICE

KEY = 'tdb_admin_panel'
PATTERN = r'^ui:admin:(premium|back):[0-9a-f]{16}$'
ASSETS = Path(__file__).resolve().parents[1] / 'mini_app'
PREMIUM_BUTTON = '⭐️ Premium'
HEADERS = {
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; script-src 'self' https://telegram.org; "
                               "style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'",
}
LOG = logging.getLogger(__name__)


class PanelError(Exception):
    def __init__(self, code, status=422):
        self.code, self.status = code, status


@dataclass
class Preview:
    token: str
    uid: int
    name: str | None
    match: str | None
    premium: bool
    invalidated: bool = False
    task: asyncio.Task | None = None


@dataclass
class Session:
    expires: int
    preview: Preview | None = None
    search: object | None = None
    channel_preview: admin_operations.ChannelPreview | None = None
    channel_search: object | None = None


def response(payload, status=200):
    return web.json_response(payload, status=status, headers=HEADERS)


def identity(user_id, name, premium, *, unavailable=False, owner=False):
    return dict(id=str(user_id), username=name, premium=premium, unavailable=unavailable, owner=owner)


def private_owner(update):
    owner = config.get_admin_user_id()
    chat = update.effective_chat
    if owner is not None and getattr(update.effective_user, 'id', None) == owner and (
            getattr(chat, 'type', None), getattr(chat, 'id', None)) == ('private', owner):
        return owner
    return None


class AdminPanel:
    def __init__(self, app, url, authenticate, started_at):
        self.app, self.url = app, url
        self.authenticate, self.started_at = authenticate, started_at
        self.card_lock = asyncio.Lock()
        self.change_lock = asyncio.Lock()
        self.owner = None
        self.launch = None
        self.tool_launches = {}
        self.sessions = OrderedDict()
        self.request_count = 0
        self.profile_retry_at = 0.
        self.jobs = set()
        self.closing = False

    def routes(self, http, path):
        for asset in ('', 'admin.js', 'admin.css'):
            http.router.add_get(path + asset, self.page)
        for asset in ('immunity', 'resources', 'admin_tools.js'):
            http.router.add_get(path + asset, self.page)
        http.router.add_post(path + 'api', self.api)

    async def page(self, request):
        name = request.path.rsplit('/', 1)[-1] or 'admin.tpl'
        if name in ('immunity','resources'):
            expected = self.tool_launches.get(name)
            if (self.closing or self.owner is None or self.owner != config.get_admin_user_id()
                    or not expected or request.query.get('launch') != expected):
                return response({'error': 'expired'}, 403)
            name = 'admin_tools.tpl'
        headers = dict(HEADERS)
        if name.endswith('.tpl'):
            headers['Content-Type'] = 'text/html; charset=utf-8'
        return web.FileResponse(ASSETS / name, headers=headers)

    def reset(self):
        self.owner = None
        self.launch = secrets.token_urlsafe(24)
        self.tool_launches = {name:secrets.token_urlsafe(24) for name in ('immunity','resources')}
        self.sessions.clear()

    def keyboard(self):
        rows = [[InlineKeyboardButton(PREMIUM_BUTTON, web_app=WebAppInfo(f'{self.url}?launch={self.launch}'))]]
        for name, label in (('immunity', '🛡️ Иммунитет'), ('resources', '📊 Ресурсы')):
            rows.append([InlineKeyboardButton(label, web_app=WebAppInfo(
                f'{self.url}{name}?launch={self.tool_launches[name]}'))])
        return InlineKeyboardMarkup(rows)

    async def open(self, update, owner):
        async with self.card_lock:
            self.reset()
            await update.effective_message.reply_text('Администрирование', reply_markup=self.keyboard())
            self.owner = owner

    def authorize(self, data):
        now = int(time.time())
        launch = data.get('launch')
        section = data.get('section', 'premium')
        if not isinstance(section, str):
            raise PanelError('expired', 403)
        expected = self.launch if section=='premium' else self.tool_launches.get(section)
        try:
            uid, signature, expires = self.authenticate(data.get('initData'), self.app.bot.token, self.started_at, now)
            if (uid != config.get_admin_user_id() or uid != self.owner
                    or not isinstance(launch, str) or launch != expected or self.closing):
                raise ValueError
        except (ValueError, KeyError, UnicodeError, RecursionError):
            raise PanelError('expired', 403) from None
        key = launch, signature
        for old, session in list(self.sessions.items()):
            if now >= session.expires:
                self.sessions.pop(old)
        if key not in self.sessions:
            if len(self.sessions) >= 24:
                raise PanelError('busy', 429)
            self.sessions[key] = Session(expires)
        return key, self.sessions[key]

    def check_session(self, key, session):
        if (self.sessions.get(key) is not session or self.closing or self.owner is None
                or config.get_admin_user_id() != self.owner or time.time() >= session.expires):
            raise PanelError('expired', 403)

    async def api(self, request):
        if self.request_count >= 4:
            return response({'error': 'busy'}, 429)
        self.request_count += 1
        started = time.monotonic()
        try:
            async with asyncio.timeout(12):
                if request.content_type != 'application/json' or request.query_string:
                    raise PanelError('invalid', 400)
                data = await request.json()
                if not isinstance(data, dict):
                    raise PanelError('invalid', 400)
                result = response(await self.handle(data))
                if data.get('section') == 'resources':
                    result.headers['Server-Timing'] = f'resources;dur={(time.monotonic() - started) * 1000:.1f}'
                return result
        except PanelError as exc:
            return response({'error': exc.code}, exc.status)
        except (ValueError, UnicodeError, RecursionError):
            return response({'error': 'invalid'}, 400)
        except (OSError, sqlite3.Error):
            LOG.warning('Administrative data unavailable')
            return response({'error': 'store'}, 503)
        except TimeoutError:
            return response({'error': 'busy'}, 503)
        finally:
            self.request_count -= 1

    async def handle(self, data):
        key, session = self.authorize(data)
        action = data.get('action')
        section = data.get('section', 'premium')
        if section == 'resources':
            if action != 'metrics':
                raise PanelError('invalid', 400)
            return await asyncio.to_thread(admin_operations.resources, self.app)
        if section == 'immunity':
            return await self.immunity(data, key, session)
        if action == 'open':
            return {'status': 'ok'}
        if action == 'list':
            return self.list(data.get('after'))
        if action == 'lookup':
            # Invalidate a previous preview even when this search fails.
            session.preview = None
            session.search = search = object()
            return await self.lookup(data.get('query'), key, session, search)
        if action == 'confirm':
            return await self.confirm(data.get('confirm'), key, session)
        raise PanelError('invalid', 400)

    async def immunity(self, data, key, session):
        action = data.get('action')
        policy = html_protection.path()
        if action == 'confirm':
            return await self.confirm_immunity(data.get('confirm'), key, session, policy)

        if action == 'list':
            start = data.get('after', '0')
            if not isinstance(start, str) or (start != '0' and html_protection.broadcaster(start) != start):
                raise PanelError('invalid')
            channels, _ = await asyncio.to_thread(html_protection.read, policy)
            items = sorted((uid for uid in channels if int(uid)>int(start)),key=int)[:26]
            names = {}
            if items:
                try:
                    names = await videos.fetch_users_by_ids(self.app.bot_data['aiohttp'], items[:25])
                except (TwitchAPIError, config.ConfigurationError):
                    pass
            self.check_session(key, session)
            return {'channels': [{'id': uid, 'login': names.get(uid)} for uid in items[:25]],
                    'next': items[24] if len(items)>25 else None}

        session.channel_preview = None
        session.channel_search = marker = object()
        if action == 'lookup':
            query = data.get('query')
            if not isinstance(query, str) or len(query)>26:
                raise PanelError('invalid')
            try:
                user = await videos.fetch_user_by_login(self.app.bot_data['aiohttp'],query.strip().removeprefix('@'))
            except (TwitchAPIError, config.ConfigurationError):
                raise PanelError('twitch', 503) from None
            if user is None:
                raise PanelError('unknown', 404)
            uid, login, enabled = user.id, user.login, True
        elif action == 'remove':
            uid, login, enabled = data.get('id'), None, False
        else:
            raise PanelError('invalid', 400)
        if html_protection.broadcaster(uid) != uid or uid is None:
            raise PanelError('invalid')
        channels, revision = await asyncio.to_thread(html_protection.read, policy)
        self.check_session(key, session)
        if session.channel_search is not marker:
            raise PanelError('conflict', 409)
        result = {'id': uid, 'login': login, 'protected': uid in channels}
        if (uid in channels) != enabled:
            token = secrets.token_urlsafe(24)
            session.channel_preview = admin_operations.ChannelPreview(token, uid, enabled, revision)
            result['confirm'] = token
        return result

    async def confirm_immunity(self, token, key, session, policy):
        async with self.change_lock:
            preview = session.channel_preview
            if not isinstance(token, str) or preview is None or token != preview.token:
                raise PanelError('conflict', 409)
            self.check_session(key, session)
            if preview.task is None:
                preview.task = self.start_job(self.finish_immunity(policy, preview, key, session))
            task = preview.task
        return await asyncio.shield(task)

    async def finish_immunity(self, policy, preview, key, session):
        def check():
            self.check_session(key, session)
            if session.channel_preview is not preview:
                raise PanelError('conflict', 409)

        try:
            await asyncio.to_thread(html_protection.change, policy, preview.channel, preview.enabled,
                                    preview.revision, check=check)
        except html_protection.PolicyConflict:
            raise PanelError('conflict', 409) from None
        return {'status': 'ok'}

    def start_job(self, operation):
        task = asyncio.create_task(operation)
        self.jobs.add(task)
        task.add_done_callback(self.job_done)
        return task

    def job_done(self, task):
        self.jobs.discard(task)
        if not task.cancelled():
            # A client timeout may have left nobody awaiting this stored result.
            task.exception()

    def list(self, after):
        start = 0 if after is None else config.parse_telegram_user_id(after)
        if start is None:
            raise PanelError('invalid', 400)
        owner = config.get_admin_user_id()
        ids = db_privileges.page(start, owner, 26)
        items = []
        for uid in ids[:25]:
            known = db_telegram.profile(uid)
            items.append(identity(uid, None, True, unavailable=known is None) |
                         {'lastUsername': known['username'] if known else None})
        return {'users': items, 'next': str(ids[24]) if len(ids) > 25 else None}

    async def get_profile(self, uid):
        if time.monotonic() < self.profile_retry_at:
            return None
        observed_at = time.time_ns()
        try:
            async with asyncio.timeout(3):
                chat = await self.app.bot.get_chat(uid)
        except RetryAfter as exc:
            self.profile_retry_at = time.monotonic() + max(1, retry_seconds(exc))
            return None
        except (TelegramError, OSError, TimeoutError):
            return None
        if (chat.type, chat.id) != ('private', uid):
            return None
        name = db_telegram.username(chat.username)
        db_telegram.observe(uid, name, observed_at)
        return name,

    async def resolve(self, query):
        if not isinstance(query, str) or len(query) > 40:
            raise PanelError('invalid')
        query = query.strip()
        if re.fullmatch(r'[0-9]+', query):
            uid = config.parse_telegram_user_id(query)
            if uid is None:
                raise PanelError('invalid')
            profile = await self.get_profile(uid)
            return uid, profile, None
        match = db_telegram.username(query.removeprefix('@'))
        if match is None:
            raise PanelError('invalid')
        ids = db_telegram.candidates(match, 2)
        if not ids:
            raise PanelError('unknown')
        if len(ids) != 1:
            raise PanelError('ambiguous')
        uid, = ids
        profile = await self.get_profile(uid)
        if profile is None:
            raise PanelError('profile')
        if profile[0] is None or profile[0].lower() != match.lower():
            raise PanelError('rename')
        return uid, profile, match.lower()

    async def lookup(self, query, key, session, search):
        uid, profile, match = await self.resolve(query)
        self.check_session(key, session)
        if session.search is not search:
            raise PanelError('conflict', 409)
        is_owner = uid == config.get_admin_user_id()
        premium = is_owner or db_privileges.has_access(uid)
        if profile is None and not (is_owner or premium or db_telegram.profile(uid) is not None):
            raise PanelError('unknown')
        name = profile[0] if profile is not None else None
        user = identity(uid, name, premium, unavailable=profile is None, owner=is_owner)
        if is_owner:
            return {'user': user, 'status': 'owner'}
        preview = Preview(secrets.token_urlsafe(24), uid, name, match, premium)
        session.preview = preview
        return {'user': user, 'confirm': preview.token, 'operation': 'revoke' if premium else 'grant'}

    async def confirm(self, token, key, session):
        async with self.change_lock:
            preview = session.preview
            if not isinstance(token, str) or preview is None or token != preview.token:
                raise PanelError('conflict', 409)
            self.check_session(key, session)
            if preview.task is None:
                if preview.match is not None:
                    fresh = await self.get_profile(preview.uid)
                    if fresh is None:
                        session.preview = None
                        raise PanelError('profile')
                    if fresh[0] is None or fresh[0].lower() != preview.match:
                        session.preview = None
                        raise PanelError('rename', 409)
                self.check_session(key, session)
                if (session.preview is not preview or preview.invalidated
                        or preview.uid == config.get_admin_user_id()
                        or db_privileges.has_access(preview.uid) != preview.premium):
                    raise PanelError('conflict', 409)
                mode = 'revoke' if preview.premium else 'grant'
                if mode == 'grant':
                    if not db_privileges.grant(preview.uid):
                        raise PanelError('conflict', 409)
                    batch, cleanup = None, None
                else:
                    if not db_privileges.revoke(preview.uid):
                        raise PanelError('conflict', 409)
                    batch = self.app.bot_data.get(admin_batch.KEY)
                    cleanup = admin_batch.stop_batch(self.app, preview.uid)
                for active in self.sessions.values():
                    other = active.preview
                    if other is not None and other is not preview and other.uid == preview.uid:
                        other.invalidated = True
                preview.task = self.start_job(self.finish(preview, mode, batch, cleanup))
            task = preview.task
        return await asyncio.shield(task)

    async def finish(self, preview, mode, batch, cleanup):
        result = 'granted' if mode == 'grant' else 'revoked'
        if cleanup is not None:
            outcome, = await asyncio.gather(asyncio.shield(cleanup), return_exceptions=True)
            if batch.cleanup_failed or isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                LOG.warning('Revoked batch cleanup not confirmed')
                result = 'batch'
        return {'status': result, 'user': identity(preview.uid, preview.name, mode == 'grant')}

    async def close(self):
        self.closing = True
        self.sessions.clear()
        await asyncio.gather(*self.jobs, return_exceptions=True)


async def admin_command(update, context):
    owner = private_owner(update)
    if owner is not None and (panel := context.application.bot_data.get(KEY)) is not None:
        await panel.open(update, owner)


async def admin_callback(update, context):
    # Telegram messages sent before the direct Mini App button can remain in chat.
    await CallbackReply(update.callback_query).send(STALE_ACTION_NOTICE)
