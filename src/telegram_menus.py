"""Reconcile private command scopes from video lifecycle events."""

import asyncio
from collections import OrderedDict
from datetime import timedelta
import logging
import sqlite3
import time

from telegram import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault
from telegram.error import RetryAfter, TelegramError

from . import config
from .database import db_privileges, db_telegram

KEY = 'tdb_telegram_menus'
LOG = logging.getLogger(__name__)


def commands(*, video=False, owner=False):
    result = [BotCommand('help', 'Как пользоваться ботом')]
    if video:
        result.append(BotCommand('video', 'Моё скачивание'))
    if owner:
        result.append(BotCommand('admin', 'Управление доступом'))
    return result


def changed(app, user_id):
    menus = app.bot_data.get(KEY)
    if menus is not None:
        asyncio.get_running_loop().call_soon(menus.request, user_id)


class Menus:
    def __init__(self, app, video):
        self.app = app
        self.video = video
        self.pending = set()
        self.recent = OrderedDict()
        self.applied = OrderedDict()
        self.wake = asyncio.Event()
        self.task = None
        self.bootstrap = True
        self.defaults = False
        self.retry_at = 0.

    def observe(self, user_id):
        now = time.monotonic()
        if self.recent.get(user_id, 0) > now:
            return
        self.recent[user_id] = now + 300
        self.recent.move_to_end(user_id)
        if len(self.recent) > 512:
            self.recent.popitem(last=False)
        self.request(user_id)

    def request(self, user_id):
        if user_id is not None:
            if len(self.pending) >= 128 and user_id not in self.pending:
                # Spill events before the API can create an untracked scope.
                try:
                    db_telegram.mark_scopes((user_id,))
                except (OSError, sqlite3.Error):
                    self.recent.pop(user_id, None)
                    LOG.warning('Telegram command scope could not be queued')
            else:
                self.pending.add(user_id)
            self.wake.set()

    def desired(self, user_id):
        return (self.video is not None and self.video.menu_video(user_id), user_id == config.get_admin_user_id())

    def seed(self):
        db_telegram.invalidate_scopes()
        owner = config.get_admin_user_id()
        if owner is not None:
            self.pending.add(owner)
        if self.video is not None:
            self.pending.update(self.video.menu_users())
        db_telegram.mark_scopes(db_privileges.list_users())
        self.bootstrap = False

    async def _api(self, call, *args, **kwargs):
        async with asyncio.timeout(5):
            if not await call(*args, **kwargs):
                raise TelegramError('Command scope update not accepted')

    async def sync(self):
        if self.bootstrap:
            self.seed()
        if self.pending:
            db_telegram.mark_scopes(self.pending)
            self.pending.clear()
        if not self.defaults:
            await self._api(self.app.bot.set_my_commands, commands(), scope=BotCommandScopeAllPrivateChats())
            await self._api(self.app.bot.delete_my_commands, scope=BotCommandScopeDefault())
            self.defaults = True

        after = 0
        retry = False
        while users := db_telegram.dirty_scopes(after, 32):
            for uid in users:
                after = uid
                try:
                    video, owner = self.desired(uid)
                    desired = video, owner
                    if self.applied.get(uid) != desired:
                        # A failed write can have reached Telegram. Reconcile the
                        # next event without trusting the prior acknowledgement.
                        self.applied.pop(uid, None)
                        scope = BotCommandScopeChat(uid)
                        if video or owner:
                            await self._api(self.app.bot.set_my_commands, commands(video=video, owner=owner), scope=scope)
                        else:
                            await self._api(self.app.bot.delete_my_commands, scope=scope)
                    self.applied[uid] = desired
                    self.applied.move_to_end(uid)
                    if len(self.applied) > 512:
                        self.applied.popitem(last=False)
                    if uid not in self.pending and self.desired(uid) == (video, owner):
                        db_telegram.applied_scope(uid, video or owner)
                    else:
                        self.request(uid)
                except RetryAfter:
                    raise
                except (TelegramError, OSError, TimeoutError, sqlite3.Error):
                    self.recent.pop(uid, None)
                    retry = True
        return retry

    async def run(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            for attempt in range(3):
                delay = 2 ** attempt
                delay = max(delay, self.retry_at - time.monotonic()) if self.retry_at else delay
                try:
                    if self.retry_at > time.monotonic():
                        await asyncio.sleep(self.retry_at - time.monotonic())
                    if not await self.sync():
                        break
                except RetryAfter as exc:
                    seconds = exc.retry_after
                    seconds = seconds.total_seconds() if isinstance(seconds, timedelta) else float(seconds)
                    self.retry_at = time.monotonic() + max(seconds, 1)
                    delay = self.retry_at - time.monotonic()
                    if delay > 30:
                        break  # Durable dirty rows wait for the next real event.
                except (TelegramError, OSError, TimeoutError, sqlite3.Error):
                    LOG.warning('Telegram command menu synchronization unavailable')
                if attempt < 2:
                    await asyncio.sleep(delay)

    def start(self):
        self.task = asyncio.create_task(self.run())
        self.wake.set()

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
