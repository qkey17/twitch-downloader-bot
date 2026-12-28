from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from .ui_labels import (
    BACK_TO_LIST, CANCEL, CHAT_GENERIC, CREATE_CHAT, RECREATE_CHAT, VOD_LINK,
    ready_chat_label,
)


def cancel_button(callback_data):
    return InlineKeyboardButton(CANCEL, callback_data=callback_data)


def vod_link_button(url):
    return InlineKeyboardButton(VOD_LINK, url=url)


def create_chat_button(callback_data):
    return InlineKeyboardButton(CREATE_CHAT, callback_data=callback_data)


def back_to_list_button(callback_data):
    return InlineKeyboardButton(BACK_TO_LIST, callback_data=callback_data)


def chat_link_button(url):
    return InlineKeyboardButton(CHAT_GENERIC, url=url)


def ready_chat_rows(ready, open_callback, recreate_callback, *, owner=True):
    rows = [[InlineKeyboardButton(ready_chat_label(ready) if owner else 'Показать карточку чата', callback_data=open_callback)]]
    if owner:
        rows.append([InlineKeyboardButton(RECREATE_CHAT, callback_data=recreate_callback)])
    return rows


def build_info_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([])
