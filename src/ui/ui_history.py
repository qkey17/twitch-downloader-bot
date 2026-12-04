import html
from .result_actions import stack_actions
from src.live_capture import captured_live, generation_capture
from .live_status import lines
from src import config
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from .ui_constants import *
from .ui_formatters import _fmt_len, vod_metadata_text
from .ui_labels import FILES
from .ui_keyboards import chat_link_button, vod_link_button
from src.config import HTML_PUBLISH_MODE
from src.html_publisher import (
    is_local_html_reference,
    local_html_relative_path,
    local_published_html_status,
)


def _format_button(it: dict):
    url = it.get("html_url")

    if is_local_html_reference(url):
        return None
    if url and HTML_PUBLISH_MODE == "public" and local_published_html_status(url) is True:
        return chat_link_button(url)

    if it.get("fmt") == "html_online":
        return None

    if not config.HISTORY_ENABLED:
        return None

    history_id = it.get("history_id")
    if type(history_id) is not int or not 0 < history_id < 2**63:
        return None
    return InlineKeyboardButton(FILES, callback_data=f"{CB_HIST_FILES_PREFIX}h{history_id}")


def format_vod_summary(it: dict, *, unknown_stats=False):
    duration = _fmt_len(it.get('length_seconds'))

    def count(key):
        value = it.get(key)
        if not unknown_stats:
            return value or 0  # Preserve existing history/result formatting.
        if type(value) is not int or value < 0:
            return '—'
        try:
            text = str(value)
        except ValueError:
            return '—'
        return text if len(text) <= 64 else '—'
    return (vod_metadata_text(it.get('channel'), it.get('title'), duration, it.get('created_at'),
                              counts=(count('messages'), count('unique_users')))
            + lines(it, ready=bool(it.get('html_url'))))


def ready_offer_text(ready):
    meta, stats = ready.get('meta') or {}, ready.get('stats') or {}
    item = {key:meta.get(key) for key in ('created_at', 'length_seconds')}
    if type(item['length_seconds']) is not int or not 0 <= item['length_seconds'] < 10**18:
        item['length_seconds'] = None
    # Bound only this action screen, leaving other cards unchanged. Account for
    # astral characters conservatively; the parsed text stays below 4096 units.
    for key, limit in (('channel', 120), ('title', 1200)):
        value = meta.get(key)
        item[key] = value[:limit] if isinstance(value, str) else None
    item.update(messages=stats.get('messages'), unique_users=stats.get('unique_users'))
    item['captured_during_live'] = generation_capture(ready)
    item['html_url'] = ready.get('html_ref')
    item['live_state'] = ready.get('live_state')
    return format_vod_summary(item, unknown_stats=True)


def build_history_card(item, *, files_delivered=False):
    fmt = item.get('fmt') or '—'
    html_ref = item.get('html_url')
    local_html_path = (local_html_relative_path(html_ref)
                       if local_published_html_status(html_ref) is True else None)
    text = format_vod_summary(item)
    if local_html_path:
        text += f"\n📄 Локальный HTML\nHTML сохранён локально: <code>{html.escape(local_html_path)}</code>"
    elif fmt == 'html_online' and HTML_PUBLISH_MODE == 'local':
        text += '\n📄 Локальный HTML недоступен'

    primary = _format_button(item)
    rows = [[primary]] if primary is not None else []
    if (files_delivered and isinstance(html_ref, str) and html_ref.startswith(('https://', 'http://'))
            and not (primary is not None and primary.url == html_ref)):
        rows.insert(0, [chat_link_button(html_ref)])
    if item.get('vod_url'):
        rows.append([vod_link_button(item['vod_url'])])
    markup = InlineKeyboardMarkup(rows or [[]])
    return text, stack_actions(markup) if fmt == 'html_online' else markup


def build_history_page(items: list[dict], page: int, per_page: int, total_items: int | None = None):
    total = len(items) if total_items is None else max(0, int(total_items))
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))

    if total_items is None:
        start = page * per_page
        end = min(start + per_page, total)
        page_items = items[start:end]
    else:
        page_items = items[:per_page]

    cards = [build_history_card(item) for item in page_items]

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"{CB_HIST_PAGE}{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data=CB_NOOP))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"{CB_HIST_PAGE}{page + 1}"))

    nav_kb = InlineKeyboardMarkup([nav]) if nav else None

    return cards, nav_kb
