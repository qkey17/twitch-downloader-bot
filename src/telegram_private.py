"""Reject non-private updates before Telegram user operations run."""

import asyncio
from collections import OrderedDict
import logging
import sqlite3
import time
from datetime import timedelta

from telegram import Message
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import ApplicationHandlerStop

from .database import db_telegram
from .telegram_menus import KEY as MENU_KEY

ALLOWED_UPDATES = ['message', 'edited_message', 'callback_query', 'my_chat_member',
                   'channel_post', 'edited_channel_post']
NON_PRIVATE = {'group', 'supergroup', 'channel'}
KEY = 'tdb_private_gate'
LOG = logging.getLogger(__name__)


def retry_seconds(error):
    delay = error.retry_after
    return delay.total_seconds() if isinstance(delay, timedelta) else float(delay)


class Exits:
    def __init__(self, bot):
        self.bot = bot
        self.pending = {}
        self.recent = OrderedDict()

    def request(self, chat_id, *, direct=False):
        if (chat_id in self.pending or len(self.pending) >= 16
                or time.monotonic() < self.recent.get(chat_id, 0)):
            return
        self.pending[chat_id] = asyncio.create_task(self.leave(chat_id, direct))

    async def leave(self, chat_id, direct):
        cooldown = 30
        target = None if direct else chat_id
        try:
            for attempt in range(3):
                try:
                    async with asyncio.timeout(5):
                        if target is None:
                            details = await self.bot.get_chat(chat_id)
                            parent = getattr(details, 'parent_chat', None)
                            if getattr(parent, 'type', None) != 'channel':
                                return
                            target = parent.id
                        if await self.bot.leave_chat(target):
                            cooldown = 5
                            return
                    delay = 1 + attempt
                except (BadRequest, Forbidden):
                    return  # Future evidence of membership can retry.
                except RetryAfter as exc:
                    delay = max(1, retry_seconds(exc))
                    cooldown = max(cooldown, delay)
                except (TelegramError, OSError, TimeoutError):
                    delay = 1 + attempt
                if attempt == 2 or delay > 10:
                    break
                await asyncio.sleep(delay)
            LOG.warning('Telegram chat exit could not be confirmed')
        finally:
            self.pending.pop(chat_id, None)
            self.recent[chat_id] = time.monotonic() + cooldown
            self.recent.move_to_end(chat_id)
            if len(self.recent) > 128:
                self.recent.popitem(last=False)

    async def close(self):
        pending = tuple(self.pending.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def guard(update, context):
    chat = update.effective_chat
    user = update.effective_user
    query = update.callback_query
    membership = update.my_chat_member
    chat_type = getattr(chat, 'type', None)
    if chat_type in NON_PRIVATE:
        member = membership.new_chat_member if membership else None
        if member is None or (member.user.id == context.bot.id and (
                member.status in ('member', 'administrator', 'creator') or
                member.status == 'restricted' and member.is_member)):
            exits = context.application.bot_data.get(KEY)
            if exits is not None:
                exits.request(chat.id, direct=bool(getattr(chat, 'is_direct_messages', False)))

    message = update.message or update.edited_message
    inbound = query.message if query else message
    uid = getattr(user, 'id', None)
    if (chat_type != 'private' or type(uid) is not int or not 0 < uid <= 2**63 - 1
            or chat.id != uid or getattr(user, 'is_bot', False)
            or not isinstance(inbound, Message) or inbound.chat_id != uid
            or getattr(inbound.chat, 'is_direct_messages', False)
            or getattr(inbound, 'sender_chat', None) is not None
            or membership is not None
            or (query is not None and getattr(inbound.from_user, 'id', None) != context.bot.id)):
        if query is not None:
            try:
                async with asyncio.timeout(1):
                    await query.answer()
            except (TelegramError, OSError, TimeoutError):
                pass
        raise ApplicationHandlerStop

    # Edited messages can carry an old profile. Only direct messages and
    # authenticated callbacks are observations of the current account.
    if update.edited_message is None:
        try:
            known = db_telegram.profile(uid)
            observed = db_telegram.username(user.username)
            now = time.time_ns()
            if known is None or known['username'] != observed or now - known['observed_at'] >= 86_400_000_000_000:
                db_telegram.observe(uid, observed, now)
        except (OSError, sqlite3.Error):
            LOG.warning('Telegram private profile could not be recorded')
    menus = context.application.bot_data.get(MENU_KEY)
    if menus is not None:
        menus.observe(uid)
