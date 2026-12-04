"""Apply shared actions to an individual VOD card, preserving its own navigation."""
from telegram import InlineKeyboardMarkup
from .ui_labels import BACK_TO_LIST, VOD_LINK


def vod_actions(context, owner, chat, markup, *, fragment_vod_id=None, ready=None, live=False):
    # Information cards and action offers opt in; result cards only supply ready.
    if ready:
        from .html_file_action import keyboard
        markup = keyboard(context, owner, chat, ready, markup)
    action = None
    if fragment_vod_id is not None and not ready:
        from src.video_mini_app import button
        action = button(context, owner, chat, fragment_vod_id, live=live)
    if markup is None and action is None:
        return None
    primary, links, navigation, back = [], [], [], []
    for row in markup.inline_keyboard if markup else ():
        groups = {name: [] for name in ('primary', 'links', 'navigation', 'back')}
        for item in row:
            data = item.callback_data or ''
            if item.text == BACK_TO_LIST:
                groups['back'].append(item)
            elif data.startswith('ui:histpage:') or data in ('ui:history', 'noop'):
                groups['navigation'].append(item)
            elif item.text == VOD_LINK:
                groups['links'].append(item)
            else:
                groups['primary'].append(item)
        for name, target in (('primary', primary), ('links', links),
                             ('navigation', navigation), ('back', back)):
            if groups[name]:
                target.append(groups[name])
    return InlineKeyboardMarkup(primary + ([[action]] if action else []) + links + navigation + back)
