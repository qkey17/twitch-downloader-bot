import html
from .ui_formatters import fmt_hhmmss, vod_duration_html


def build_progress_text(meta: dict, vod_url: str, fmt: str, messages: int, unique_users: int, parts: int, elapsed_s: float, done: bool) -> str:
    title = meta.get("title") or "—"
    channel = meta.get("channel") or "—"
    vod_len = meta.get("vod_len") or "—"
    elapsed = fmt_hhmmss(int(elapsed_s))
    status_line = "⏳ Чат загружен · Подготовка HTML" if done else "⏳ Загрузка чата"

    return (
        f"{status_line}\n\n"
        f"VOD: <code>{vod_url}</code>\n"
        f"Канал: <b>{html.escape(channel)}</b>\n"
        f"Название: <b>{html.escape(title)}</b>\n"
        f"Длительность VOD: {vod_duration_html(vod_len)}\n"
        f"Формат: <b>{fmt.upper()}</b>\n\n"
        f"Сообщений: <b>{messages}</b>\n"
        f"Уникальных пользователей: <b>{unique_users}</b>\n"
        f"Файлов: <b>{parts}</b>\n"
        f"Время обработки: <b>{elapsed}</b>"
    )


def short_status_text(text: str) -> str:
    if not any(separator in text for separator in ('. ', '! ', '? ', '\n')) and not text.endswith('..'):
        return text.removesuffix('.')
    return text


def about_text() -> str:
    return (
        "Бот загружает 📖 чат 📹 VOD и показывает список 📹 VODs канала.\n\n"
        "Подробнее — /chat."
    )


OPEN_VOD = (
    "Отправьте название канала, чтобы посмотреть список записей, "
    "либо прямую ссылку на запись, чтобы сразу её открыть."
)


def premium_block(text):
    return "<b>Premium</b>\n" + text


def video_information(premium=False):
    text = OPEN_VOD + (
        '\n\nСкорость загрузки такая, что фрагмент длительностью <code>05:00</code> '
        'скачивается приблизительно <code>02:30</code>.'
    )
    return text + ('\n\n' + premium_block(
        'Доступно скачивание фрагментов длиной более пяти минут.') if premium else '')
