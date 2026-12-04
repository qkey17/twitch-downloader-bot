"""Validation for previously issued, generation-pinned offer buttons."""
import base64
import hashlib
import hmac
import re
from .callbacks import attached_bot_callback

PREFIX = 'ui:ready:'
_PATTERN = re.compile(re.escape(PREFIX) + r'1[A-Za-z0-9_-]{51}')


def _tag(bot, owner, chat, payload):
    key = bot.token
    if not isinstance(key, str) or not key:
        raise ValueError('Signing key unavailable')
    return hmac.new(key.encode(), f'tcd-ready-v1:{owner}:{chat}:'.encode() + payload,
                    hashlib.sha256).digest()[:12]


def selection(update, context):
    q = update.callback_query
    message, data = q.message, q.data or ''
    if message is None or not _PATTERN.fullmatch(data):
        return None
    if not attached_bot_callback(q, context.bot):
        return None
    try:
        encoded = data[len(PREFIX)+1:]
        raw = base64.urlsafe_b64decode(encoded + '=')
        if len(raw) != 38 or base64.urlsafe_b64encode(raw).decode().rstrip('=') != encoded:
            return None
        payload, tag = raw[:26], raw[26:]
        if not hmac.compare_digest(tag, _tag(context.bot, update.effective_user.id, message.chat_id, payload)):
            return None
        from src.database.db_results import normalize_vod_id
        vod = normalize_vod_id(str(int.from_bytes(payload[16:25], 'big')))
        return vod, payload[:16].hex()
    except (ValueError, TypeError):
        return None
