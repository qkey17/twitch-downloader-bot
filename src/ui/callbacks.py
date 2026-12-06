"""One bounded acknowledgement per handler invocation; never log callback data."""
import asyncio
import logging
from unicodedata import category
from telegram.error import TelegramError
from .ui_labels import (
    ACTION_PENDING_NOTICE, PROCESSING_NOTICE, READY_UNAVAILABLE,
    STALE_ACTION_NOTICE, VOD_BUSY_NOTICE,
)
from .ui_texts import short_status_text


def callback_notice(text, emoji=None):
    if not text:
        return text
    if text[0] == 'ℹ' or category(text[0]) == 'So':
        return short_status_text(text)[:200]
    if emoji is None:
        emoji = {
            ACTION_PENDING_NOTICE: '⏳',
            PROCESSING_NOTICE: '⏳',
            VOD_BUSY_NOTICE: '⏳',
            READY_UNAVAILABLE: '❌',
            'Файлы не найдены': '❌',
            'История отключена': 'ℹ️',
        }.get(text, '⚠️')
    return f'{emoji} {short_status_text(text)}'[:200]

# Only retired/malformed variants of these established routes. New/unknown
# prefixes must not be silently treated as stale by a global catch-all.
STALE_CALLBACK_PATTERN = r'^ui:(?:histpage|histfiles|histvod|pending_cancel|format_cancel|video|vcancel)(?::|$)'


def attached_bot_callback(query, bot):
    """For historical buttons without a live card binding, trust Telegram's source markup."""
    message = query.message
    sender_id = getattr(getattr(message, 'from_user', None), 'id', None)
    if type(sender_id) is not int or sender_id != bot.id:
        return False
    markup = getattr(message, 'reply_markup', None)
    return any(query.data == b.callback_data for row in (markup.inline_keyboard if markup else ()) for b in row)


class CallbackReply:
    def __init__(self, query):
        self.query, self.attempted, self.ok = query, False, False

    async def send(self, text=None, *, emoji=None):
        if self.attempted:
            return self.ok
        self.attempted = True  # Includes failures, timeout and coroutine cancellation.
        try:
            async with asyncio.timeout(3):
                if not text:
                    await self.query.answer()
                elif text in (STALE_ACTION_NOTICE, VOD_BUSY_NOTICE):
                    await self.query.answer(callback_notice(text, emoji), show_alert=False)
                else:
                    await self.query.answer(callback_notice(text, emoji))
            self.ok = True
        except (TelegramError, TimeoutError):
            try:
                logging.getLogger(__name__).warning('callback_answer_failed')
            except Exception:
                pass
        return self.ok


async def stale_callback(update, context):
    await CallbackReply(update.callback_query).send(STALE_ACTION_NOTICE)
