"""Apply shared actions to an individual VOD card, preserving its own navigation."""
from telegram import InlineKeyboardMarkup


def vod_actions(context, owner, chat, markup, *, vod_id=None, ready=None, live=False):
    if ready:
        from .html_file_action import keyboard
        markup = keyboard(context, owner, chat, ready, markup)
        vod_id = vod_id or ready.get('vod_id')
    if vod_id is None:
        return markup
    from src.handlers.handlers_video import button
    action = button(context, owner, chat, vod_id, live=live)
    if action is None:
        return markup
    rows = list(markup.inline_keyboard if markup else ())
    # Keep the original buttons and order, including list/history navigation.
    return InlineKeyboardMarkup(rows + [[action]])
