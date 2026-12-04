from datetime import datetime, timezone
from html import escape
import re

MONTHS_RU = ('янв','фев','мар','апр','май','июн','июл','авг','сен','окт','ноя','дек')


def fmt_hhmmss(total_seconds: int) -> str:
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _fmt_dt_utc(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        if re.search(r'[Tt ]24:', iso):
            return '—'
        dt = datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return f'{dt.day} {MONTHS_RU[dt.month-1]} {dt.year:04d} {dt.hour:02d}:{dt.minute:02d} UTC'
    except Exception:
        return "—"


def _fmt_len(seconds: int | None) -> str:
    if type(seconds) is not int or seconds <= 0:
        return "—"
    return fmt_hhmmss(seconds)


def vod_duration_html(value: str) -> str:
    return f'<code>{value}</code>' if re.fullmatch(r'[0-9]{2,}:[0-9]{2}:[0-9]{2}', value) else '—'


def vod_date_html(iso: str | None) -> str:
    date = _fmt_dt_utc(iso)
    if date == '—':
        return date
    day, clock, zone = date.rsplit(' ', 2)
    return f'{day} <code>{clock}</code> {zone}'


def vod_time_lines(duration, created_at, *, counts=None):
    """Duration and UTC date rows for Telegram HTML cards."""
    duration_row = f'⏱ {vod_duration_html(duration)}'
    if counts is not None:
        messages, users = counts
        duration_row += f' • 💬 {messages} • 👥 {users}'
    return duration_row, f'🗓 {vod_date_html(created_at)}'


def vod_metadata_text(channel, title, duration, created_at, *, counts=None):
    """Common metadata block; callers own truncation, states and extra rows."""
    return '\n'.join((
        f'🟣 {escape(channel or "—")}',
        f'🎬 {escape(title or "Без названия")}',
        *vod_time_lines(duration, created_at, counts=counts),
    ))
