from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from .ui_constants import *
from .ui_labels import (
    CREATE_CHAT,
    CANCEL, VOD_LINK
)


def cancel_button(callback_data):
    return InlineKeyboardButton(CANCEL, callback_data=callback_data)


def vod_link_button(url):
    return InlineKeyboardButton(VOD_LINK, url=url)


def build_format_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(CREATE_CHAT, callback_data=CB_FMT_HTML_ONLINE),
        ],
        [
            cancel_button(CB_FORMAT_CANCEL),
        ]
    ])


def build_info_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([])


def build_about_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([])
