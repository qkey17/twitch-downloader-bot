from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from .ui_constants import *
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


def ready_chat_rows(ready, open_callback, recreate_callback):
    return [
        [InlineKeyboardButton(ready_chat_label(ready), callback_data=open_callback)],
        [InlineKeyboardButton(RECREATE_CHAT, callback_data=recreate_callback)],
    ]


def build_format_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            create_chat_button(CB_FMT_HTML_ONLINE),
        ],
        [
            cancel_button(CB_FORMAT_CANCEL),
        ]
    ])


def build_info_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([])


def build_about_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([])
