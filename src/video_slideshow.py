"""Local Bot API rich video delivery, inside the worker's durable sending fence."""
from dataclasses import dataclass
from decimal import Decimal
import html
import re

from telegram import InputFile
from telegram.error import TelegramError

from src.telegram_api import LOCAL_BASE_URL
from src.twitch_api import video_hls as hls
from src.video_fragments import UNKNOWN

LIMIT = 50
FORMAT = 'slideshow-v1'


def eligible(op):
    return (type(op['owner']) is int and op['owner'] > 0 and op['owner'] == op['chat']
            and not op.get('live') and list(op['interval']) == [0, op['duration']])


def enabled(op):
    # Only the new-job writer may opt in. Never infer delivery mode on resume.
    return op.get('delivery') == FORMAT and eligible(op)


def require(condition):
    if not condition:
        raise hls.VideoError(UNKNOWN)


def interval(part):
    start, end = Decimal(part['start']), Decimal(part['end'])
    require(0 <= start < end)
    return f'{hls.clock(start)} — {hls.clock(end)}'


def video_block(part, media):
    return dict(type='video', video=dict(type='video', media=media, supports_streaming=True),
                caption=dict(text=interval(part)))


def request(op):
    from src.video_mini_app import operation_card

    sent, confirmed = op['sending'], op['confirmed']
    require(enabled(op) and sent and sent['number'] == len(confirmed) + 1
            and op['cursor'] < sent['next'] <= op['total'])
    offset = len(confirmed) // LIMIT * LIMIT
    prior = confirmed[offset:]
    params = {'chat_id': op['chat']}
    if prior:
        message = prior[0]['message_id']
        require(type(message) is int and message > 0)
        params['message_id'] = message
    blocks = []
    for number, part in enumerate(prior, offset + 1):
        require(part['number'] == number and part['message_id'] == message
                and re.fullmatch(r'[a-zA-Z0-9_-]{1,256}', part['file_id']))
        blocks.append(video_block(part, part['file_id']))
    blocks.append(video_block(sent, 'attach://clip'))
    media = dict(type='slideshow', blocks=blocks) if prior else blocks[0]
    # Card text is escaped HTML; strip formatting before decoding literal titles.
    text = html.unescape(re.sub(r'<[^>]*>', '', operation_card(op)))
    progress = ('Готово' if sent['next'] == op['total']
                else f'До {hls.clock(Decimal(sent["end"]))}')
    if offset:
        progress += f' · Карточка {offset // LIMIT + 1}'
    parts = f'Части {offset + 1}–{sent["number"]}' if prior else f'Часть {sent["number"]}'
    text += f'\n{progress} · {parts}'
    params['rich_message'] = dict(blocks=[dict(type='paragraph', text=text), media],
                                  skip_entity_detection=True)
    return params, prior


@dataclass(frozen=True)
class Video:
    file_id: str
    file_size: int


@dataclass(frozen=True)
class Receipt:
    chat_id: int
    message_id: int
    video: Video


def receipt(result, op, prior):
    chat, mid = result['chat'], result['message_id']
    require(chat['type'] == 'private' and chat['id'] == op['owner']
            and type(mid) is int and mid > 0)
    blocks = result['rich_message']['blocks']
    require(len(blocks) == 2 and blocks[0]['type'] == 'paragraph')
    if prior:
        require(mid == prior[0]['message_id'] and blocks[1]['type'] == 'slideshow')
        media = blocks[1]['blocks']
    else:
        require(all(part['message_id'] != mid for part in op['confirmed']))
        media = blocks[1:]
    require(len(media) == len(prior) + 1 and all(b['type'] == 'video' for b in media))
    for part, block in zip(prior, media):
        require(block['video']['file_id'] == part['file_id'])
    last = media[-1]['video']
    require(last['file_size'] == op['sending']['size']
            and re.fullmatch(r'[a-zA-Z0-9_-]{1,256}', last['file_id']))
    return Receipt(chat['id'], mid, Video(last['file_id'], last['file_size']))


async def append(manager, op, output):
    """Call once after saving sending, under deliver's existing timeout/error handling."""
    bot = manager.app.bot
    require(bot.local_mode and bot.base_url == LOCAL_BASE_URL + bot.token)
    require(manager.operation is op and manager.active and manager.sending
            and manager.active_owner == op['owner'] and op['sending']
            and not op['sending'].get('rich_attempted'))
    manager.verify_checkpoint(op)
    params, prior = request(op)
    method = 'editMessageText' if prior else 'sendRichMessage'
    name = interval(op['sending']).replace(':', '-').replace(' — ', '_')
    with output.open('rb') as stream:
        params['clip'] = InputFile(stream, filename=f'TCD_{name}.mp4', read_file_handle=False)
        # Persist before the HTTP call. An uncertain edit must not be replayed.
        pending = dict(op['sending'], rich_attempted=True)
        manager.state.save(dict(op, sending=pending))
        op['sending'] = pending
        try:
            result = await bot.do_api_request(method, api_kwargs=params, connect_timeout=5,
                                              pool_timeout=5, write_timeout=360, read_timeout=1800)
            message = receipt(result, op, prior)
        except (TelegramError, TimeoutError, OSError, KeyError, IndexError, TypeError, ValueError):
            raise hls.VideoError(UNKNOWN) from None
    manager.verify_checkpoint(op)
    manager.commit(op, message)
