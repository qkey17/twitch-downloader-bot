"""Authorization for new Telegram chat disclosures and replacement requests."""
import asyncio
import sqlite3
import time
from src import admin_access
from src.twitch_api import videos

UNAVAILABLE = 'Этот VOD недоступен на Twitch. Сохранённый чат доступен с Premium.'
UNKNOWN = 'Не удалось проверить VOD. Попробуйте ещё раз.'
OWNER_ONLY = 'Повторная обработка готового чата доступна только владельцу.'


async def visibility(application, vod_id, channel_id=None):
    """Coalesce only in-flight exact-ID checks; never cache a negative result."""
    vod_id = str(vod_id)
    if not videos._id(vod_id) or len(vod_id) > 20:
        return None
    data = application.bot_data
    pending = data.setdefault('chat_visibility_pending', {})

    async def check():
        try:
            async with asyncio.timeout(5):
                rows = (await videos._get_json(data['aiohttp'], '/videos', {'id': vod_id}))['data']
                if isinstance(rows, list):
                    if not rows:
                        return False
                    if len(rows) == 1 and isinstance(rows[0], dict):
                        row = rows[0]
                        if (row.get('id') == vod_id and videos._id(row.get('user_id'))
                                and row.get('type') in ('archive', 'upload', 'highlight')):
                            return row
        except Exception:
            pass
        return None

    task = pending.get(vod_id)
    if task is None:
        task = pending[vod_id] = asyncio.create_task(check())
        task.add_done_callback(lambda done: pending.pop(vod_id, None) if pending.get(vod_id) is done else None)
    result = await asyncio.shield(task)
    if isinstance(result, dict):
        return True if not channel_id or result['user_id'] == channel_id else None
    return result


class ReadAccess:
    """One disclosure: reuse a fresh exact public check, never cache the user's role."""
    def __init__(self, context, user_id, vod_id, *, channel_id=None):
        self.context, self.user_id, self.vod_id = context, user_id, vod_id
        self.channel_id = channel_id
        self.checked_at = None
        self.status = None

    async def __call__(self):
        return await read_notice(self.context, self.user_id, self.vod_id,
                                 channel_id=self.channel_id, proof=self)


async def read_notice(context, user_id, vod_id, *, channel_id=None, proof=None):
    if admin_access.role(user_id):
        return None
    if proof is not None and proof.checked_at is not None and time.monotonic() - proof.checked_at < 5:
        status = proof.status
    else:
        status = await visibility(context.application, vod_id, channel_id)
        if proof is not None:
            proof.checked_at, proof.status = time.monotonic(), status
    if admin_access.role(user_id) or status is True:
        return None
    return UNAVAILABLE if status is False else UNKNOWN


def current_head(vod_id):
    from src.database import db_results as results
    con = results._connect()
    try:
        row = con.execute('SELECT result_id FROM html_current WHERE vod_id=? AND fmt=?', (vod_id, 'html_online')).fetchone()
        return row['result_id'] if row else None
    finally:
        con.close()


async def start_notice(context, user_id, vod_id, regenerate=False):
    from src.database import db_results as results
    from src.live_capture import generation_incomplete
    from src.twitch_api.live import current_stream, match_stream
    if admin_access.is_owner(user_id):
        return None
    if regenerate:
        return OWNER_ONLY
    try:
        ready = results.get_ready_result(vod_id)
        con = results._connect()
    except (OSError, sqlite3.Error):
        return UNKNOWN
    try:
        row = con.execute('''SELECT r.* FROM html_current h JOIN html_results r ON r.id=h.result_id
                             WHERE h.vod_id=? AND h.fmt='html_online' ''', (vod_id,)).fetchone()
        removed = con.execute('SELECT 1 FROM html_removed_heads WHERE vod_id=? AND fmt=?', (vod_id, 'html_online')).fetchone()
    except (OSError, sqlite3.Error):
        return UNKNOWN
    finally:
        con.close()
    if row is None and not removed:
        return None if ready is None else UNKNOWN
    if row is not None and row['state'] == 'ready' and results.evicted_result(row):
        status = await visibility(context.application, vod_id)
        return None if status is True else UNAVAILABLE if status is False else UNKNOWN
    if ready and generation_incomplete(ready):
        try:
            async with asyncio.timeout(5):
                http = context.application.bot_data['aiohttp']
                rows = (await videos._get_json(http, '/videos', {'id': vod_id}))['data']
                if rows == []:
                    return UNAVAILABLE
                if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                    return UNKNOWN
                video = rows[0]
                channel = ready.get('meta', {}).get('channel_id')
                if (video.get('id') != vod_id or video.get('type') != 'archive'
                        or channel and video.get('user_id') != channel):
                    return UNKNOWN
                stream = await current_stream(http, video.get('user_id'), fresh=True)
                live = match_stream(video.get('stream_id'), stream)
                if live is False:
                    return None
                if live is None:
                    return UNKNOWN
        except Exception:
            return UNKNOWN
    return OWNER_ONLY
