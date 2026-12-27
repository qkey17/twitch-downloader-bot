"""Progressive, bounded archive lists; legacy one-card browser remains available."""
import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import html
import json
import re
import sys
import time
import zlib
from src import channel_archive, additional_video
from src.additional_video import HiddenVod
from src.twitch_api.client import TwitchAPIError
from src.twitch_api.live import stream_observation, match_stream, TTL

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from src.channel_browser import BrowseView, ChannelBrowser, VodSelection
from src.ui.ui_formatters import _fmt_dt_utc
from src.ui.ui_labels import BACK_TO_LIST


PREFIX = 'ui:vl:'
PAGE_SIZE = 5
GROUP_SIZE = 12
LOOKAHEAD_REQUESTS = 3
LOOKAHEAD_SECONDS = 15
LIST_METADATA_BUDGET = 8 * 1024 * 1024
EVICT_IDLE_SECONDS = 60
_CALLBACK = re.compile(r'ui:vl:([0-9a-f]{16}):([0-9]{1,9}):(prev|next|retry|pages|group|page|select|info|back)(?::([0-9]{1,6}))?')


@dataclass(frozen=True, slots=True)
class ListVod:
    id: str
    created_at: str
    stream_id: str
    card_data: bytes  # Shared compressed metadata for a bounded batch of at most 100.
    card_index: int

    def details(self):
        return json.loads(zlib.decompress(self.card_data))[self.card_index]


def _compact_batch(vods):
    if not vods:
        return [], 0
    details = [(vod.title[:240], vod.duration[:32], vod.thumbnail_url[:1024]) for vod in vods]
    data = zlib.compress(json.dumps(details, ensure_ascii=False, separators=(',', ':')).encode(), level=1)
    rows = [ListVod(vod.id, vod.created_at, vod.stream_id, data, index)
            for index, vod in enumerate(vods)]
    # Count both retained indexes, their references, and container slack.
    cost = (sys.getsizeof(data) + sum(sys.getsizeof(row) + sys.getsizeof(row.id)
            + sys.getsizeof(row.created_at) + (sys.getsizeof(row.stream_id) if row.stream_id else 0)
            + 120 for row in rows))
    return rows, cost


@dataclass(frozen=True)
class ListView(BrowseView):
    items: tuple = ()
    page: int = 0
    page_count: int = 0
    grid: bool = False
    group: int = 0
    live_vod_ids: frozenset = frozenset()
    archived_ids: frozenset = frozenset()
    exhausted: bool = True
    archive_incomplete: bool = False
    archive_limited: bool = False
    can_load_more: bool = False

    @property
    def at_last_group(self):
        return (self.group + 1) * GROUP_SIZE >= self.page_count


@dataclass(frozen=True)
class VodInformation:
    owner_id: int
    index: int
    view: ListView


def callback(view, action, number=None):
    data = f'{PREFIX}{view.session_id}:{view.revision}:{action}'
    if number is not None:
        data += f':{number}'
    if not _CALLBACK.fullmatch(data) or len(data.encode()) > 64:
        raise ValueError('Invalid list callback')
    return data


class VodListBrowser(ChannelBrowser):
    def retire(self, view):
        if self.is_current(view):
            self._sessions.pop(view.session_id, None)

    def __init__(self, *, max_metadata_bytes=LIST_METADATA_BUDGET, **limits):
        super().__init__(**limits)
        if type(max_metadata_bytes) is not int or max_metadata_bytes <= 0:
            raise ValueError('Invalid list metadata budget')
        self.max_metadata_bytes = max_metadata_bytes

    def _reserve(self, session, added):
        if not self._live(session):
            return False
        required = getattr(session, 'metadata_bytes', 0) + added
        if required > self.max_metadata_bytes:
            return False
        used = sum(getattr(other, 'metadata_bytes', 0) for other in self._sessions.values())
        if used + added > self.max_metadata_bytes:
            now = self.clock()
            idle = [other for other in self._sessions.values() if other is not session and not other.busy
                    and now - getattr(other, 'last_used', now) >= EVICT_IDLE_SECONDS]
            for other in sorted(idle, key=lambda value: value.last_used):
                if getattr(other, 'metadata_bytes', 0):
                    del self._sessions[other.token]
                    used -= other.metadata_bytes
                    if used + added <= self.max_metadata_bytes:
                        break
        if used + added > self.max_metadata_bytes:
            return False
        session.metadata_bytes = required
        return True

    @staticmethod
    def _merge_hidden(session, records, boundary):
        # Public Twitch video wins. A server archive only supplies chat.
        public_streams = {v.stream_id for v in session.vods if v.stream_id}
        public_starts = {channel_archive.timestamp(v.created_at) for v in session.vods if not v.stream_id}
        by_stream, by_start = defaultdict(list), defaultdict(list)
        for row in session.archives.values():
            if row.id in session.ids:
                continue
            if row.stream_id:
                by_stream[row.stream_id].append(row)
            else:
                by_start[channel_archive.timestamp(row.created_at)].append(row)
        hidden = session.hidden
        starts = Counter(item.identity.epoch for item in hidden)
        for item in hidden:
            stamp = item.identity.epoch
            if item.stream_id in public_streams or stamp in public_starts:
                continue
            matches = by_stream.get(item.stream_id)
            if not matches and starts[stamp] == 1:
                matches = by_start.get(stamp)
            if matches and len(matches) == 1:
                archive = matches[0]
                if archive.id in records:
                    del records[archive.id]
                    records[item.id] = replace(item, archive_id=archive.id)
                    continue
            if session.complete or (boundary is not None and stamp > boundary):
                records[item.id] = item

    def _merge_visible(self, session):
        # Add archive rows only after reaching their chronological boundary.
        # A later primary page can supersede a previously visible hidden row.
        archives = getattr(session, 'archives', {})
        records = {vod.id: vod for vod in session.vods}
        boundary = getattr(session, 'last_date', None)
        for vod in archives.values():
            if session.complete or (boundary is not None and channel_archive.timestamp(vod.created_at) > boundary):
                records.setdefault(vod.id, vod)
        if getattr(session, 'hidden', ()):
            self._merge_hidden(session, records, boundary)
        previous = getattr(session, 'list_items', ())
        items = tuple(records.pop(vod.id) for vod in previous if vod.id in records)

        def order(vod):
            if isinstance(vod, HiddenVod):
                return (-vod.identity.epoch, 1, vod.id)
            stamp, number = channel_archive.order(vod)
            return (stamp, 0, number)

        session.list_items = items + tuple(sorted(records.values(), key=order))
        session.archived_ids = frozenset(archives) - session.ids

    async def _load(self, http, session, wanted):
        session.last_used = self.clock()
        return await self._fill(http, session, PAGE_SIZE + 1, initial=True)

    async def _fetch_page(self, http, session):
        if hasattr(session, 'archives') or not additional_video.provider.configured():
            return await self._primary_page(http, session)
        task = asyncio.create_task(additional_video.discover(session.login))
        try:
            return await self._primary_page(http, session, task)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _primary_page(self, http, session, extra=None):
        await super()._load(http, session, session.position)
        if not self._live(session):
            return BrowseView('expired')
        if session.status in ('ready', 'empty', 'empty_page'):
            if not hasattr(session, 'archives'):
                session.busy = True
                try:
                    records = channel_archive.candidates(session.channel.id)
                    archives = await channel_archive.confirmed(http, session.channel.id, records)
                    if not self._live(session):
                        return BrowseView('expired')
                    archive_rows, cost = [], 0
                    for start in range(0, len(archives or ()), 100):
                        batch, size = _compact_batch(archives[start:start+100])
                        archive_rows.extend(batch)
                        cost += size
                    retained = not cost or self._reserve(session, cost)
                    session.archives = {v.id: v for v in archive_rows} if retained else {}
                    session.archive_incomplete = archives is None or not retained
                    session.archive_limited = len(records) >= channel_archive.MAX_CANDIDATES
                    await self._refresh_live(http, session)
                    if extra is not None and self._live(session):
                        done, _ = await asyncio.wait({extra}, timeout=.35)
                        if done and additional_video.provider.configured():
                            hidden = tuple(v for v in extra.result()
                                           if v.identity.broadcaster_id == session.channel.id
                                           and v.identity.login == session.channel.login.lower()
                                           and v.stream_id != getattr(session, 'live_stream_id', None))
                            # Include strings, dataclasses and spare index capacity.
                            cost = sum(1536 + sys.getsizeof(v.title) for v in hidden)
                            if cost and self._reserve(session, cost):
                                session.hidden = hidden
                finally:
                    session.busy = False
            if not self._live(session):
                return BrowseView('expired')
            self._merge_visible(session)
        return self._view(session)

    async def _fill(self, http, session, needed, *, initial=False, retry=False):
        view = self._view(session)
        try:
            async with asyncio.timeout(LOOKAHEAD_SECONDS):
                for _ in range(LOOKAHEAD_REQUESTS):
                    if not (initial or retry or (view.loaded < needed and view.can_load_more)):
                        return view
                    initial = retry = False
                    view = await self._fetch_page(http, session)
                    if not isinstance(view, ListView):
                        return view
        except TimeoutError:
            if not self._live(session):
                return BrowseView('expired')
            if session.vods or session.complete:
                # Preserve records if the timeout happened during optional
                # archive or LIVE enrichment of the initial response.
                if not hasattr(session, 'archives'):
                    session.archives = {}
                    session.archive_incomplete = True
                self._merge_visible(session)
            if session.complete:
                self._normal_status(session)
            else:
                session.status, session.reason = 'api_error', 'timeout'
        else:
            if view.loaded < needed and view.can_load_more:
                session.status, session.reason = 'api_error', 'lookahead_budget'
        return self._view(session)

    def _append_page(self, session, page, cursor, wanted):
        unique = self._unique_page(session, page, cursor)
        public = [vod for vod in unique if vod.viewable == 'public']
        try:
            dates = [channel_archive.timestamp(vod.created_at) for vod in public]
            if dates and getattr(session, 'last_date', max(dates)) < max(dates):
                raise ValueError('Unordered continuation')
        except (ValueError, TypeError, OverflowError):
            raise TwitchAPIError('Invalid archive chronological boundary') from None
        compact, added = _compact_batch(public)
        if cursor is not None:
            added += sys.getsizeof(cursor) + 64  # Keep every cursor for exact cycle detection.
        if not self._reserve(session, added):
            session.status, session.reason = 'api_error', 'list_memory'
            return
        session.vods.extend(compact)
        session.ids.update(vod.id for vod in compact)
        if dates:
            session.last_date = min(dates)
        session.pages += 1
        session.cursor = cursor
        if cursor is not None:
            session.cursors.add(cursor)
        session.complete = cursor is None
        self._normal_status(session)

    def _view(self, session):
        base = super()._view(replace(session, position=min(session.position, max(0,len(session.vods)-1))))
        items = getattr(session, 'list_items', ())
        page = session.position // PAGE_SIZE
        group = getattr(session, 'group', 0)
        grid = getattr(session, 'grid', False)
        frontier = ((group + 1) * GROUP_SIZE if grid else page + 1) * PAGE_SIZE >= len(items)
        can_load = (session.cursor is not None and not session.blocked
                    and base.status not in ('api_error', 'rate_limited'))
        complete = session.complete and hasattr(session, 'archives')
        if session.blocked:
            base = replace(base, status='api_error')
        elif complete and base.status in ('ready', 'empty'):
            base = replace(base, status='ready' if items else 'empty')
        if not frontier and base.status in ('api_error', 'rate_limited'):
            base = replace(base, status='ready', reason=None, can_retry=False, retry_after=None)
        if getattr(session, 'list_selected', False):
            base = replace(base, status='selected', reason=None, can_retry=False, retry_after=None)
        base = replace(base, vod=items[session.position] if session.position<len(items) else None,
                       position=session.position, loaded=len(items), complete=complete,
                       has_next=(session.position // PAGE_SIZE + 1) * PAGE_SIZE < len(items))
        return ListView(**vars(base), items=items, page=session.position//PAGE_SIZE, page_count=(len(items)+PAGE_SIZE-1)//PAGE_SIZE,
                        grid=grid, group=group,
                        archived_ids=getattr(session, 'archived_ids', frozenset()),
                        exhausted=session.complete, can_load_more=can_load,
                        archive_incomplete=getattr(session, 'archive_incomplete', False),
                        archive_limited=getattr(session, 'archive_limited', False),
                        live_vod_ids=frozenset(v.id for v in items[page*PAGE_SIZE:(page+1)*PAGE_SIZE]
                            if not isinstance(v, HiddenVod) and 0 <= time.monotonic()-getattr(session, 'live_checked_at', 0) < TTL
                            and match_stream(v.stream_id, getattr(session, 'live_stream_id', None)) is True))

    async def _refresh_live(self, http, session):
        stream_id, checked_at = await stream_observation(http, session.channel.id)
        if self._live(session):
            session.live_stream_id = stream_id
            session.live_checked_at = checked_at

    async def handle_callback(self, http, owner, data, chat, message):
        match = _CALLBACK.fullmatch(data or '')
        if not match:
            return BrowseView('invalid')
        token, revision, action, number = match.groups()
        if (action in ('group', 'page', 'select', 'info')) != (number is not None):
            return BrowseView('invalid')
        checked = await super().handle_callback(http, owner, f'ui:cv:{token}:{revision}:noop', chat, message)
        if not isinstance(checked, ListView):
            return checked
        session = self._sessions[token]
        if checked.status == 'selected' and action != 'back':
            return BrowseView('stale')
        pages = checked.page_count
        value = int(number or 0)
        if ((action in ('select', 'info') and not (checked.page*5 <= value < min(checked.page*5+5, len(checked.items))))
                or (action == 'page' and value >= pages)
                or (action == 'group' and value >= (pages+GROUP_SIZE-1)//GROUP_SIZE)):
            return BrowseView('invalid')
        session.last_used = self.clock()
        session.expires = session.last_used + self.ttl
        if action == 'select' and isinstance(checked.items[value], HiddenVod):
            return BrowseView('invalid')
        if action in ('info', 'select'):
            await self._refresh_live(http, session)
            if not self.is_current(checked):
                return BrowseView('stale')
        if action == 'info':
            return VodInformation(owner, value, self._view(session))
        if session.revision == 999999999:
            self.retire(checked)
            return BrowseView('expired')
        session.revision += 1
        if action == 'retry' and checked.can_retry:
            pages_needed = (checked.group + 1) * GROUP_SIZE if checked.grid else checked.page + 1
            needed = pages_needed * PAGE_SIZE + 1
            return await self._fill(http, session, needed, retry=True)
        if action == 'select':
            session.position = value
            # Opening a card must not consume the pending continuation error.
            session.list_selected = True
            vod = checked.items[value]
            return VodSelection(owner, vod.id, f'https://www.twitch.tv/videos/{vod.id}', session.channel.login, self._view(session))
        if action in ('page', 'prev', 'next'):
            page = value if action == 'page' else checked.page + (-1 if action == 'prev' else 1)
            session.position = max(0, min(pages-1, page))*PAGE_SIZE
            session.grid = False
            if action != 'prev':
                needed = (session.position // PAGE_SIZE + 1) * PAGE_SIZE + 1
                if checked.can_load_more and checked.loaded < needed:
                    return await self._fill(http, session, needed)
        elif action in ('pages', 'group'):
            session.grid = pages > 1
            session.group = checked.page // GROUP_SIZE if action == 'pages' else value
            if session.grid and (action == 'pages' or value > checked.group):
                needed = (session.group + 1) * GROUP_SIZE * PAGE_SIZE + 1
                if checked.can_load_more and checked.loaded < needed:
                    return await self._fill(http, session, needed)
        elif action == 'back':
            session.list_selected = False
            session.grid = False
        # Reuse the bounded stream cache so LIVE markers stay current during
        # navigation without reloading any of the cached videos pages.
        if session.channel:
            session.busy = True
            try:
                await self._refresh_live(http, session)
            finally:
                session.busy = False
            if not self._live(session):
                return BrowseView('expired')
        return self._view(session)


def build_list(view):
    if not isinstance(view, ListView) or not view.channel:
        texts = {'not_found': 'Канал не найден. Проверьте имя или ссылку.',
                 'empty': 'ℹ️ У канала нет опубликованных VODs',
                 'limit': 'Достигнут лимит списка VODs. Полный список не загружен.'}
        return texts.get(view.status, 'Не удалось загрузить полный список VODs. Повторите попытку позже.'), None
    text = f'🟣 {html.escape(view.channel.display_name)}'
    if view.archive_incomplete:
        text += '\nНе удалось проверить архив.'
        if not any(isinstance(v, HiddenVod) for v in view.items):
            text += ' Показаны только VODs Twitch.'
    elif view.archive_limited:
        text += '\n⚠️ Архив ограничен 500 кандидатами'
    if view.status == 'limit':
        text += '\nДостигнут защитный лимит. Показана загруженная часть списка VODs.'
    elif view.status in ('api_error', 'rate_limited'):
        if view.reason == 'list_memory':
            text += '\nНедостаточно ресурсов для догрузки. Повторите попытку позже.'
        elif view.reason == 'lookahead_budget':
            text += '\n⚠️ Достигнут лимит догрузки за одно действие'
        else:
            text += '\nНе удалось загрузить следующую порцию VODs.' if view.items else '\nНе удалось загрузить VODs.'
        if view.retry_after:
            text += f' Повторите через {view.retry_after} с.'
        if not view.can_retry:
            text += ' Откройте список заново.'
    if view.complete and not view.items:
        return text+'\nℹ️ У канала нет опубликованных VODs', None
    button = lambda label, action, n=None: InlineKeyboardButton(label, callback_data=callback(view, action, n))
    rows = []
    if view.grid:
        numbers = range(view.group*12, min(view.page_count, (view.group+1)*12))
        choices = [button(str(n+1), 'page', n) for n in numbers]
        rows.extend(choices[i:i+4] for i in range(0, len(choices), 4))
        arrows = []
        if view.group:
            arrows.append(button('⬅️', 'group', view.group-1))
        if not view.at_last_group:
            arrows.append(button('➡️', 'group', view.group+1))
        if arrows:
            rows.append(arrows)
        if view.can_retry:
            rows.append([button('Повторить', 'retry')])
        rows.append([button(BACK_TO_LIST, 'back')])
    else:
        for n in range(view.page*5, min(len(view.items), (view.page+1)*5)):
            label = _fmt_dt_utc(view.items[n].created_at)
            if view.items[n].id in view.live_vod_ids:
                label = '🔴LIVE'
            elif isinstance(view.items[n], HiddenVod):
                label = '🕶️ ' + label
            rows.append([button(label, 'info', n)])
        nav = []
        if view.page:
            nav.append(button('⬅️', 'prev'))
        if view.page_count > 1:
            label = f'Стр. {view.page+1}'
            if view.complete:
                label += f'/{view.page_count}'
            nav.append(button(label, 'pages'))
        if view.has_next:
            nav.append(button('➡️', 'next'))
        if nav:
            rows.append(nav)
    if view.can_retry and not view.grid:
        rows.append([button('Повторить', 'retry')])
    return text, InlineKeyboardMarkup(rows) if rows else None
