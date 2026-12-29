"""Generate a local Telegram interface reference from the current TCD checkout."""
import ast
import asyncio
import base64
from collections import Counter
from datetime import datetime, timedelta
from contextlib import ExitStack
from dataclasses import replace
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / 'src' / 'ui' / 'assets'
OUTPUT = ROOT / '_out' / 'interface-canvas' / 'index.html'
sys.path.insert(0, str(ROOT))

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from src import admin_batch, telegram_menus, video_mini_app
from src.handlers import handlers_admin
from src.channel_browser import BrowseView
from src.handlers import handlers_chat, handlers_cmd, handlers_input, handlers_vod, handlers_vod_info
from src.twitch_api.videos import ArchiveVod, TwitchUser
from src.ui import ui_history, ui_labels
from src.ui.ui_channel_vods import build_channel_vod_card
from src.ui.vod_card_actions import vod_actions
from src.vod_list import ListView, build_list, _compact_batch
from src.workers.worker_progress import _build_progress_card, cancel_keyboard

VOD = '123456789'
URL = f'https://www.twitch.tv/videos/{VOD}'
META = dict(title='Вечерний эфир < Q&A', channel='sever_demo',
            created_at='2026-10-30T00:04:00Z', length_seconds=22178)
STATS = dict(messages=1090, unique_users=47)
REF = 'https://example.invalid/public_html/chat_' + 'a'*32 + '.html'
READY = dict(id='a'*32, vod_id=VOD, html_ref=REF, meta=META, stats=STATS)
OWNER = 7


def blocked(*_args, **_kwargs):
    raise AssertionError('Canvas tried to access a network socket or SQLite')


def literals(file, text, *, prefix=False):
    """Select a literal from the shipping handler; fail if it changes or is ambiguous."""
    tree = ast.parse((ROOT / file).read_text(encoding='utf8'))
    values = {node.value for node in ast.walk(tree)
              if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    matches = [value for value in values if (value.startswith(text) if prefix else value == text)]
    if len(matches) != 1:
        raise ValueError(f'Expected one source literal in {file}: {text}')
    return matches[0]


def mock_context():
    from src import video_fragments

    bot = NS(token='canvas-fixture', id=42, local_mode=True)
    app = NS(bot=bot, bot_data={video_fragments.KEY: object()}, running=True)
    app.bot_data[video_mini_app.KEY] = video_mini_app.MiniApp(app, 'https://example.invalid/vod-fragment/')
    return NS(application=app, bot=bot, user_data={})


def rows(markup):
    result = [[button.text for button in row] for row in markup.inline_keyboard] if markup else []
    assert not any('<code>' in text for row in result for text in row)
    return result


def mini_app(fragment=False, *, duration=22178, limit=None, error=None, frames=False, live=False, single=False, measured=True):
    """Use the real Mini App template, style and script against an inert local adapter."""
    folder = ROOT / 'src' / 'mini_app'
    template = (folder / 'index.tpl').read_text(encoding='utf8')
    css = (folder / 'app.css').read_text(encoding='utf8')
    js = (folder / 'app.js').read_text(encoding='utf8').replace('</script', '<\\/script')
    template = template.replace('<link rel="stylesheet" href="app.css">', f'<style>{css}</style>')
    template = template.replace('<script defer src="https://telegram.org/js/telegram-web-app.js?65"></script>', '')
    template = template.replace('<script defer src="app.js"></script>', '')
    assert 'src=' not in template
    from io import BytesIO
    from PIL import Image
    from src.twitch_api.video_hls import Quality
    qualities = [Quality('1080p60', 4_500_000, 'https://example.invalid/'),
                 Quality('480p', 1_400_000, 'https://example.invalid/', fps=30)]
    if single:
        qualities = qualities[:1] if measured else [Quality('Исходная', 0, '', 0)]
    selection = video_mini_app.Selection('offline', 0, duration, qualities, None,
                                        live=live, source=None if measured else {})
    data = ({'error': error, 'canNotify': error == video_mini_app.video_fragments.BUSY}
            if error else selection.public(limit) | {'expiresIn': 600})
    if not error and measured:
        data['cover'] = 'data:image/png;base64,' + base64.b64encode((ASSETS/'vod.png').read_bytes()).decode()
    grid = None
    if frames:
        # Offline test material only. The app still performs its real atlas layout.
        with Image.open(ASSETS/'vod.png') as cover, BytesIO() as buffer:
            cover.resize((320,180)).save(buffer, 'PNG')
            tile = 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()
        grid = dict(width=320,height=180,cols=1,rows=1,count=1,interval=120,images=[tile])
    adapter = f"""
window.Telegram = {{WebApp:{{initData:'offline fixture',close(){{}}}}}};
window.fetch = async path => ({{
  ok: path !== 'api/data' || {str(not error).lower()}, status: path === 'api/data' && {str(bool(error)).lower()} ? 409 : 200,
  json: async () => path.endsWith('storyboard') ? {{storyboard:{json.dumps(grid)}}}
    : path.endsWith('notify') ? {{accepted:true,subscribed:true,message:{json.dumps(video_mini_app.WAITING)}}}
    : {json.dumps(data, ensure_ascii=False)}
}});
"""
    # Location search is empty for srcdoc. Provide fixture launch only in this rendering.
    before = "new URLSearchParams(location.search)"
    assert before in js
    js = js.replace(before, "new URLSearchParams('?vod=123456789.offline')")
    if fragment:
        js = js.replace('init();', 'init().then(() => chooseDuration(300));')
    return template.replace('</body>', f'<script>{adapter}\n{js}</script></body>')


async def catalog():
    groups = []
    cards = []
    edges = []

    def group(key, name):
        groups.append(dict(id=key, name=name))

    def add(key, name, via, rendered, *, image=None, source='форматировщик / фабрика', family=None, frame=None, plain=False):
        if isinstance(rendered, tuple):
            content, keyboard = rendered
        else:
            content, keyboard = rendered, None
        cards.append(dict(id=key, name=name, via=via, text=html.escape(content) if plain else content,
                          buttons=rows(keyboard), group=groups[-1]['id'], image=image,
                          source=source, family=family or key, frame=frame))
        return key

    def link(*items):
        for (start, action), (target, _) in zip(items, items[1:]):
            edges.append(dict(start=start, target=target, label=action))

    def captured(call):
        args, kw = call
        return kw.get('text', kw.get('caption', args[0] if args else '')), kw.get('reply_markup')

    ctx = mock_context()
    message = NS(chat_id=OWNER, message_id=20, reply_text=AsyncMock())
    update = NS(effective_message=message, effective_user=NS(id=OWNER), effective_chat=NS(type='private'))

    group('inputs', 'Точки входа')
    from src.input_classifier import classify_chat_input
    for key, name, value in (
        ('input.channel', 'Имя канала', META['channel']), ('input.vod', 'Прямая ссылка на VOD', URL),
        ('input.all', 'Пакет all', META['channel']+' all'), ('input.new', 'Пакет new', META['channel']+' new'),
    ):
        classify_chat_input(value)
        add(key,name,'Отправить текст в чат с ботом',value,plain=True,source='ввод пользователя')
    for key, command in [('input.help','/help'),('input.start','/start'),('input.video','/video'),('input.admin','/admin'),
                         ('input.cancel','/cancel'),('input.recover','/video recover')]:
        add(key,command,'Отправить команду боту',command,plain=True,source='ввод пользователя')
    add('input.history','Кнопка истории','Нажать кнопку истории на ранее отправленной клавиатуре',
        'История',plain=True,source='точка входа callback ui:history')

    group('entry', 'Команды и ввод')
    for key, role, name in [('help.public', None, 'Справка'), ('help.premium', 'delegate', 'Справка Premium'),
                            ('help.owner', 'owner', 'Справка владельца')]:
        with patch.object(handlers_cmd, 'role', return_value=role):
            await handlers_cmd.help_command(update, ctx)
        add(key, name, '/help в личном чате', captured(message.reply_text.await_args),
            family='help', source='ответ обработчика')
    with patch.object(handlers_cmd, 'role', return_value=None):
        await handlers_cmd.start_command(update, ctx)
    add('entry.start', 'Вступительное сообщение', '/start в личном чате', captured(message.reply_text.await_args))
    add('entry.commands', 'Меню команд', 'Открыть меню команд Telegram',
        '\n'.join(f'/{c.command}   {c.description}' for c in telegram_menus.commands()), plain=True)
    add('entry.invalid', 'Неизвестный ввод', 'Отправить неподдерживаемый запрос',
        handlers_input._INVALID, plain=True, source='константа обработчика')
    add('entry.busy', 'Повторный ввод', 'Отправить запрос, пока предыдущий проверяется',
        handlers_input._BUSY, plain=True, source='константа обработчика')

    group('browse', 'Канал и списки VOD')
    channel = TwitchUser('55', 'sever_demo', 'sever_demo')
    empty = BrowseView('empty', channel=channel)
    add('list.loading', 'Поиск записей', 'Отправить имя канала', literals('src/handlers/handlers_channel_vods.py',
        '⏳ Загрузка VODs канала'), image='vod', source='строка обработчика')
    fixture = ArchiveVod(VOD, '55', channel.login, channel.display_name, META['title'],
                         META['created_at'], META['created_at'], '6h9m38s', URL, '', 'public')
    start_date = datetime.fromisoformat(META['created_at'])
    batch = [replace(fixture, id=str(int(VOD)-n),
                     created_at=(start_date-timedelta(hours=26*n)).isoformat()) for n in range(133)]
    compact = tuple(row for first in range(0,len(batch),100) for row in _compact_batch(batch[first:first+100])[0])
    listing = ListView('ready', session_id='a'*16, revision=1, channel=channel, items=tuple(compact),
                       page_count=27, complete=True, has_next=True)
    add('list.page', 'Страница записей', 'У канала есть доступные записи', build_list(listing), image='vod')
    from src.additional_video import HiddenVod, provider
    hidden = HiddenVod(provider.Identity('12345678-1234-1234-1234-123456789abc', '55', '87654',
                                         channel.login, '2026-10-29T14:15:00Z', 5767000),
                       'Ночной перевал · прохождение')
    mixed = replace(listing, items=compact[:1] + (hidden,) + compact[1:])
    add('list.mixed', 'Общий список записей', 'Дата с ⚫️ открывает скрытый VOD',
        build_list(mixed), image='vod', family='list.page')
    add('list.page-live', 'Список с LIVE', 'Первый VOD относится к активной трансляции',
        build_list(replace(listing, live_vod_ids={VOD})), image='vod', family='list.page')
    for key, title, page, previous, following in [
        ('list.middle','Промежуточная страница',12,True,True),
        ('list.last','Последняя страница',26,True,False),
        ('list.single','Список из одной страницы',0,False,False),
    ]:
        view = (replace(listing,items=compact[:5],page_count=1,has_next=False) if key=='list.single'
                else replace(listing,page=page,position=page*5,has_previous=previous,has_next=following))
        add(key,title,'Перейти на соответствующую страницу списка',build_list(view),image='vod',family='list.page')
    for key, title, group_index in [('list.picker','Выбор страницы',0),
                                     ('list.picker-middle','Группа страниц 13–24',1),
                                     ('list.picker-last','Последняя группа страниц',2)]:
        add(key,title,'Нажать номер страницы или стрелку группы',
            build_list(replace(listing,grid=True,group=group_index)),image='vod',family='list.picker')
    frontier = replace(listing,items=compact[:26],page_count=6,page=5,position=25,complete=False,has_next=False)
    add('list.retry', 'Повтор догрузки', 'Перейти на границу и получить временную ошибку',
        build_list(replace(frontier, status='api_error', can_retry=True)), image='vod', family='list.page')
    add('list.memory', 'Лимит догрузки', 'Достичь общего бюджета списков',
        build_list(replace(frontier, status='api_error', reason='list_memory', can_retry=True)), image='vod', family='list.page')
    add('list.empty', 'Пустой канал', 'Открыть канал без записей', build_channel_vod_card(empty), image='vod')
    add('list.missing', 'Канал не найден', 'Отправить неизвестное имя', build_channel_vod_card(BrowseView('not_found')), image='vod')
    link(('list.loading','Twitch вернул записи'),('list.page','Номер страницы'),('list.picker',''))

    group('vod', 'Информация и выбор действия')
    browse = ListView('ready', session_id='b'*16, revision=1, channel=channel, items=tuple(compact[:1]),
                      page_count=1, complete=True)
    req = NS(index=0, view=browse)
    session = NS(revision=1, owner_id=OWNER, message_id=20, photo=True, expires=1200, token='b'*16, channel=channel)
    browser = NS(_view=lambda _: replace(browse, revision=session.revision), is_current=lambda _: True)
    render = AsyncMock(return_value=NS(message_id=20,photo=True,message=message,retired_id=None))
    for key, title, live, archive in [('vod.info','Доступный VOD',False,False),
                                      ('vod.live','Активная трансляция',True,False),
                                      ('vod.archive','Архивный чат',False,True)]:
        browse = replace(browse, revision=session.revision, archived_ids={VOD} if archive else frozenset(),
                         live_vod_ids={VOD} if live else frozenset())
        req.view = browse
        with patch('src.ui.result_preview.render_card', render), \
             patch.object(handlers_vod_info, 'lookup', return_value=READY if archive else None), \
             patch('src.channel_archive.saved_vod', return_value=fixture), \
             patch.object(handlers_vod_info, 'observe', AsyncMock(return_value={'value': live, 'checked_at': time.monotonic()})):
            await handlers_vod_info.show_info(browser, session, message, req, bot=ctx.bot, context=ctx)
        args = render.await_args.args
        add(key, title, 'Нажать дату записи в списке VOD', (args[2], args[3]),
            image='live' if live else 'vod', family='vod.info', source='ответ обработчика')

    for key, title, allowed, image in (
            ('vod.hidden-preview', 'Скрытый VOD с кадром', True, 'scene'),
            ('vod.hidden-fallback', 'Скрытый VOD без кадра', True, 'hidden'),
            ('vod.hidden-free', 'Скрытый VOD без Premium', False, 'hidden')):
        with patch.object(provider, 'enabled', return_value=allowed), \
             patch('src.additional_video.preview', AsyncMock(return_value=None)):
            text, markup, _ = await handlers_vod_info.hidden_card(ctx, session, message, hidden, 'c'*16)
        add(key, title, 'Открыть вторую дату общего списка', (text, markup), image=image,
            family='vod.hidden-preview', source='карточка скрытой записи · синтетический пример')
        link(('list.mixed', 'Дата'), (key, 'Вернуться к списку'), ('list.mixed', ''))
    joined = replace(hidden, archive_id='987654321')
    saved = dict(READY, vod_id=joined.archive_id, meta_json=json.dumps(dict(
        channel_id=channel.id, title=hidden.title, created_at=hidden.created_at,
        length_seconds=hidden.identity.duration)))
    for key, allowed in (('vod.hidden-archive', True), ('vod.hidden-archive-free', False)):
        with (patch.object(provider, 'enabled', return_value=allowed),
              patch('src.additional_video.preview', AsyncMock(return_value=None)),
              patch.object(handlers_vod_info, 'lookup', return_value=saved),
              patch.object(handlers_vod, 'HTML_PUBLISH_MODE', 'public'),
              patch('src.chat_access.read_notice', AsyncMock(return_value=None if allowed else 'Сохранённый чат доступен с Premium.'))):
            text, markup, _ = await handlers_vod_info.hidden_card(ctx, session, message, joined, 'd'*16)
        add(key, 'Скрытое видео и архивный чат ' + ('с Premium' if allowed else 'без Premium'),
            'Открыть дату записи с сохранённым чатом', (text, markup), image='hidden',
            family='vod.hidden-preview', source='объединённая карточка · синтетический пример')
        link(('list.mixed', 'Дата'), (key, 'Вернуться к списку'), ('list.mixed', ''))
    with patch('src.chat_access.read_notice', AsyncMock(return_value=None)), \
         patch('src.ui.live_status.observe', AsyncMock(return_value=None)), \
         patch.object(handlers_chat, 'render_card', render), \
         patch.object(handlers_chat, 'resolve_preview', AsyncMock(return_value=None)):
        for key, title, ready, back in [
            ('vod.offer-list','Выбор из списка',READY,'ui:vl:fixture:back'),
            ('vod.offer-direct','Выбор по ссылке',READY,None),
            ('vod.offer-public','Выбор обычного пользователя',READY,'ui:vl:fixture:back'),
            ('vod.offer-premium','Выбор пользователя Premium',READY,'ui:vl:fixture:back'),
            ('vod.offer-complete','Полный чат после завершения LIVE',dict(READY, meta=dict(META, captured_during_live=True)),'ui:vl:fixture:back'),
            ('vod.offer-incomplete','Неполный готовый чат',dict(READY, meta=dict(META, captured_during_live=True)),'ui:vl:fixture:back'),
        ]:
            ordinary = key in ('vod.offer-public', 'vod.offer-premium', 'vod.offer-complete')
            user = OWNER + (2 if key == 'vod.offer-premium' else int(ordinary))
            surface = NS(**(vars(message) | {'chat_id': user}))
            await handlers_chat.offer_chat(surface, ctx, user, ready, lambda: True, back)
            choice = ctx.user_data['chat_choice']
            via = 'Открыть ранее обработанный VOD обычным пользователем' if ordinary else 'Открыть ранее обработанный VOD'
            add(key, title, via, (choice['text'], choice['keyboard']),
                image='vod', family='vod.offer', source='ответ обработчика')
    from src.chat_access import UNAVAILABLE, UNKNOWN
    from src.ui.ui_keyboards import back_to_list_button
    for key, title, notice in [('vod.access-denied', 'Архивный чат без Premium', UNAVAILABLE),
                               ('vod.access-unknown', 'Доступность пока неизвестна', UNKNOWN)]:
        add(key, title, 'Открыть ранее сохранённый чат обычным пользователем',
            (notice, InlineKeyboardMarkup([[back_to_list_button('ui:vl:fixture:back')]])),
            family='vod.offer', source='политика доступа')
    add('vod.check','Проверка прямой ссылки','Отправить прямую ссылку или ID VOD',
        literals('src/handlers/handlers_chat.py','🔎 Проверка VOD'),image='vod',source='строка обработчика')
    add('vod.missing', 'Запись недоступна', 'Открыть недоступный ID',
        literals('src/handlers/handlers_vod.py','⚠️ VOD не найден или недоступен'), plain=True, source='строка обработчика')
    add('vod.metadata-unknown', 'Неизвестные поля VOD', 'Открыть запись с неполными метаданными',
        handlers_chat.direct_information_text({'channel': META['channel']}, VOD), image='vod', family='vod.info')

    group('chat', 'Обработка чата')
    job_context = NS(user_data={'download_ui':dict(owner=OWNER,chat=OWNER,vod_id=VOD,operation='fixture',phase='running')})
    cancel = cancel_keyboard(job_context)
    core = handlers_chat.direct_information_text(META, VOD)
    queue = literals('src/handlers/handlers_vod.py','\n🕒 В очереди — обработка начнётся автоматически')
    add('chat.queue','Ожидание','Начать обработку при занятых слотах',(core+queue,cancel),image='vod')
    for key, title, count, done in [('chat.download','Загрузка сообщений',180,False), ('chat.render','Подготовка HTML',1090,True)]:
        add(key,title,'Начать обработку доступной записи',
            (_build_progress_card(META, URL, count, 47, done),cancel),image='vod',family='chat.progress')
    add('chat.cancel-idle','ℹ️ Нет активных обработок','Отправить /cancel без задач',
        literals('src/handlers/handlers_cmd.py','ℹ️ Нет активных обработок'), plain=True, source='строка обработчика')
    add('chat.cancelled','Отмена завершена','Вызвать /cancel во время задачи',
        literals('src/handlers/handlers_cmd.py','⚠️ Ваши текущие и ожидающие обработки отменены'),plain=True,source='строка обработчика')
    add('chat.timeout','Время вышло','Дождаться ошибки тайм-аута VOD',
        literals('src/handlers/handlers_vod.py','Время ожидания истекло. Повторите попытку позже.'),plain=True,source='строка обработчика')
    for key, name, snapshot in [
        ('chat.restore-new','Восстановленная карточка нового VOD',None),
        ('chat.restore-ready','Восстановленная карточка готового чата',READY),
        ('chat.restore-ready-public','Восстановленная карточка обычного пользователя',READY),
    ]:
        user = OWNER + int(key == 'chat.restore-ready-public')
        record = dict(owner=user,chat=user,message=20,vod_id=VOD,meta=META,cancel_ready=snapshot,photo=True)
        ctx.user_data['download_ui'] = record
        with patch('src.chat_access.read_notice', AsyncMock(return_value=None)), \
         patch('src.ui.live_status.observe', AsyncMock(return_value=None)), \
             patch.object(handlers_vod, 'ready_generation', return_value=snapshot), \
             patch.object(handlers_chat, 'render_card', render), \
             patch.object(handlers_chat, 'resolve_preview', AsyncMock(return_value=None)), \
             patch.object(handlers_chat, 'is_busy', return_value=False):
            assert await handlers_chat.restore_cancelled_card(ctx, record)
        choice = ctx.user_data['chat_choice']
        add(key,name,'Подтвердить отмену обработки и дождаться восстановления',
            (choice['text'],choice['keyboard']),image='vod',source='перехваченная карточка восстановления')
    ctx.user_data.pop('download_ui',None)
    link(('chat.queue','Слот освободился'),('chat.download','Сообщения получены'),('chat.render',''))

    group('result','Готовые результаты и история')
    item = dict(META, **STATS, vod_id=VOD, vod_url=URL, fmt='html_online', html_url=REF, history_id=42)
    with patch('src.chat_access.read_notice', AsyncMock(return_value=None)), \
         patch('src.ui.live_status.observe', AsyncMock(return_value=None)), \
         patch.object(handlers_vod, '_html_button_url', return_value=REF), \
         patch.object(ui_history, 'HTML_PUBLISH_MODE','public'), \
         patch.object(ui_history, 'local_published_html_status',return_value=True):
        _, result, keyboard = await handlers_vod._result_card(ctx, OWNER, item, REF, READY, OWNER)
        add('result.ready','Готовый результат','Завершить обработку или получить готовый чат',(result,keyboard),image='vod')
        _, result, keyboard = await handlers_vod._result_card(ctx, OWNER, dict(item,captured_during_live=True), REF, READY, OWNER)
        add('result.incomplete','Результат обработки во время LIVE','Получить чат, собранный во время эфира',
            (result,keyboard),image='vod',family='result.ready')
        history, nav = ui_history.build_history_page([item], page=0, per_page=1, total_items=3)
        body, keys = history[0]
        combined = InlineKeyboardMarkup(list(keys.inline_keyboard)+list(nav.inline_keyboard))
        add('history.page','История результатов','Открыть историю прежней кнопкой',
            (body,vod_actions(ctx,OWNER,OWNER,combined,ready=READY)),image='vod')
        with patch.object(ui_history.config, 'HISTORY_ENABLED', True):
            legacy_item = dict(item, fmt='txt', html_url=None)
            legacy_cards, legacy_nav = ui_history.build_history_page([legacy_item], page=0, per_page=1, total_items=3)
            old_text, old_keys = ui_history.build_history_card(legacy_item, files_delivered=True)
        list_text, list_keys = legacy_cards[0]
        add('history.legacy','История с файлами','Открыть старую запись истории с сохранёнными файлами',
            (list_text,InlineKeyboardMarkup(list(list_keys.inline_keyboard)+list(legacy_nav.inline_keyboard))),
            image='vod',family='history.page')
        add('history.files-legacy','Возврат после отправки файлов','Нажать «Получить файлы» у старой записи',
            (old_text,vod_actions(ctx,OWNER,OWNER,old_keys)),image='vod',family='history.files')
        add('history.files','Карточка файлов','Открыть файлы сохранённого результата',
            (body,vod_actions(ctx,OWNER,OWNER,keys,ready=READY)),image='vod',source='фабрика истории и готового результата')
    add('history.restricted','Ограниченная карточка истории','Открыть недоступный VOD без Premium',
        (UNAVAILABLE, nav),family='history.page',source='политика доступа')
    add('history.empty','Пустая история','Открыть историю прежней кнопкой без результатов',
        literals('src/history/history_view.py','ℹ️ История пуста'),plain=True,source='строка обработчика')
    add('result.missing','Готовый чат недоступен','Открыть отсутствующий сохранённый файл',
        ui_labels.READY_UNAVAILABLE,plain=True,source='общая подпись')
    link(('history.legacy','Получить файлы'),('history.files-legacy',''))

    group('batch','Пакетная обработка')
    transport = NS(chat_id=OWNER, message_id=41, edit_caption=AsyncMock(), edit_text=AsyncMock())
    run = admin_batch.Batch(OWNER,ctx,message=transport,channel=META['channel'],channel_login=META['channel'],
                            total=8,index=2,photo=True)
    await run.summary('',detail=_build_progress_card(META,URL,420,39,False))
    add('batch.all','Пакет all / new','Отправить sever_demo all или sever_demo new от имени владельца',
        captured(transport.edit_caption.await_args),image='vod',family='batch.progress',source='перехваченная подпись')
    for key, title, value, terminal in [
        ('batch.stopping','Пакет останавливается','⏳ Остановка обработки',False),
        ('batch.failed','Пакетная ошибка','⚠️ Не удалось загрузить полный список записей',True),
        ('batch.skipped','Результат уже готов','ℹ️ Готовый чат уже доступен',False),
        ('batch.complete','Пакет завершён','✅ Массовая обработка завершена',True),
        ('batch.partial','Пакет завершён с ошибками','⚠️ Обработка завершена с ошибками',True),
    ]:
        transport = NS(chat_id=OWNER, message_id=41, edit_caption=AsyncMock(), edit_text=AsyncMock())
        run = admin_batch.Batch(OWNER,ctx,message=transport,channel=META['channel'],channel_login=META['channel'],photo=True)
        run.cancelled = key=='batch.stopping'
        await run.summary(literals('src/admin_batch.py',value),terminal=terminal)
        add(key,title,'Отправить пакетную команду и дождаться указанного состояния',
            captured(transport.edit_caption.await_args),image='vod',source='перехваченная подпись')

    with patch.object(admin_batch,'is_owner',return_value=False):
        await admin_batch.start_batch(message,ctx,OWNER,META['channel'],new_only=False)
    add('batch.denied','Пакетная команда недоступна','Отправить all или new от имени пользователя',
        captured(message.reply_text.await_args),plain=True,source='ответ обработчика')
    link(('batch.all','Готово'),('batch.complete',''))
    link(('batch.all','Отмена'),('batch.stopping',''))

    group('video','Видео VOD')
    add('video.app','Весь VOD','Владелец нажимает «Скачать видео»', '',
        frame=mini_app(),source='исходный Mini App с локальными тестовыми данными')
    add('video.app-hidden', 'Одна дорожка без оценки', 'Нет сетки кадров и подтверждённого битрейта', '',
        frame=mini_app(fragment=True, single=True, measured=False, duration=5767), source='Mini App · скрытая запись')
    add('video.app-single', 'Одна дорожка с оценкой', 'Известен битрейт, есть сетка кадров', '',
        frame=mini_app(fragment=True, single=True, frames=True), source='Mini App · тестовая сетка')
    for card in ('vod.hidden-preview', 'vod.hidden-fallback', 'vod.hidden-archive'):
        link((card, 'Скачать видео'), ('video.app-hidden', ''))
    add('video.app-live','Весь доступный VOD','Открыть Mini App из карточки LIVE', '',
        frame=mini_app(duration=5767, live=True),source='Mini App и локальная граница LIVE VOD')
    add('video.app-live-free','LIVE без Premium','Выбрать диапазон до пяти минут', '',
        frame=mini_app(duration=5767, limit=300, live=True),source='Mini App и локальная граница LIVE VOD')
    add('video.app-storyboard','Фрагмент со storyboard','Выбрать фрагмент записи с доступным storyboard', '',
        frame=mini_app(fragment=True, frames=True),source='Mini App и локальная тестовая сетка')
    add('video.app-fragment','Выбор фрагмента','Twitch · кадр временно недоступен', '',
        frame=mini_app(fragment=True),source='исходный Mini App с локальными тестовыми данными')
    from src import video_fragments
    from src.video_range_index import LIVE_UNAVAILABLE
    add('video.app-live-unavailable','Диапазон LIVE недоступен','Открыть LIVE VOD без подтверждённого начала', '',
        frame=mini_app(error=LIVE_UNAVAILABLE),source='Mini App и ответ проверки LIVE HLS')
    for key, title, settings in [
        ('video.app-free', 'Обычный пользователь', {'limit': video_fragments.FREE_SECONDS}),
        ('video.app-premium', 'Premium: весь VOD', {}),
        ('video.app-short', 'Обычный пользователь: короткий VOD', {'duration': 17, 'limit': video_fragments.FREE_SECONDS}),
        ('video.app-busy', 'Занятый видеозагрузчик', {'error': video_fragments.BUSY}),
        ('video.app-saved', 'Есть сохранённая задача', {'error': video_fragments.OWN_SAVED}),
    ]:
        add(key, title, 'Открыть «Скачать видео» из карточки VOD', '',
            frame=mini_app(**settings), source='исходный Mini App и ответы API')
    with patch('src.ui.html_file_action.lookup',return_value=READY), \
         patch('src.database.db_results._payload',return_value=(META,STATS)):
        card = video_mini_app.video_card(VOD, META)
    progress = video_mini_app.Progress(ctx.bot,OWNER,'a'*32,card,(7066,7106))
    add('video.prepare','Подготовка MP4','Подтвердить допустимый диапазон в Mini App',
        (progress.message_text(progress.text),progress.keyboard),image='vod')
    live_progress = video_mini_app.Progress(ctx.bot, OWNER, 'e'*32, card + '\n🔴 LIVE', (0, 300))
    add('video.prepare-live', 'Подготовка фрагмента LIVE', 'Подтвердить уже доступный диапазон в Mini App',
        (live_progress.message_text(live_progress.text), live_progress.keyboard), image='live', family='video.progress')
    progress.edit = AsyncMock()
    await progress.update('prepare', 60)
    add('video.preparing', 'Подготовка видео с прогрессом', 'Дождаться проверки сегментов',
        (progress.message_text(progress.text), progress.keyboard), image='vod', family='video.progress')
    for key, phase, title in [('video.mux', 'mux', 'Сборка видео'),
                              ('video.verify', 'verify', 'Проверка видео')]:
        await progress.update(phase, None)
        add(key, title, 'Дождаться окончания предыдущего этапа',
            (progress.message_text(progress.text), progress.keyboard), image='vod', family='video.progress')
    await progress.update('send', None)
    add('video.send','Отправка видео','Дождаться подготовки MP4',
        (progress.message_text(progress.text),progress.keyboard),
        image='vod',family='video.progress')
    add('video.ready','Отправленный фрагмент','Дождаться подтверждённой отправки',
        (progress.caption(7066,7108),InlineKeyboardMarkup([[handlers_vod.vod_link_button(URL)]])),image='video')
    with patch('src.ui.html_file_action.lookup', return_value=None):
        unprocessed = video_mini_app.video_card(VOD, META)
    new_video = video_mini_app.Progress(ctx.bot, OWNER, 'b'*32, unprocessed, (7066, 7106))
    add('video.prepare-unprocessed', 'Подготовка MP4 без готового чата',
        'Подтвердить диапазон для VOD без готового чата',
        (new_video.message_text(new_video.text), new_video.keyboard), image='vod', family='video.progress')
    add('video.ready-unprocessed', 'Фрагмент без готового чата',
        'Дождаться отправки фрагмента VOD без готового чата',
        (new_video.caption(7066, 7108), InlineKeyboardMarkup([[handlers_vod.vod_link_button(URL)]])),
        image='video', family='video.ready')
    for key, name, result in [
        ('video.cancelled','Подготовка видео остановлена',video_fragments.PREPARATION_STOPPED),
        ('video.prepare-error','Ошибка подготовки видео',
         'Не удалось собрать цельный MP4. Откройте /video.'),
    ]:
        future = asyncio.get_running_loop().create_future()
        future.set_result(result)
        progress_message = NS(message_id=20,delete=AsyncMock())
        video_render = AsyncMock(return_value=NS(message=progress_message,photo=True))
        terminal = video_mini_app.Progress(ctx.bot,OWNER,'d'*32,card,(7066,7106))
        with patch.object(video_mini_app,'render_card',video_render), \
             patch.object(video_mini_app,'edit_surface',AsyncMock()) as edit:
            await terminal.follow(future)
        add(key,name,'Дождаться паузы до отправки или ошибки подготовки видео',
            edit.await_args.args[3], image='vod', source='редактирование Progress.follow')
    add('video.error','Отправка не подтверждена','Получить неопределённый результат отправки',
        video_mini_app.result_text(video_fragments.UNKNOWN),
        plain=True,source='строка отправителя и оформление процесса')
    link(('video.app','Скачать видео'),('video.prepare','MP4 готов'),('video.send','Telegram подтвердил'),('video.ready',''))
    link(('video.app','Нет готового чата'),('video.prepare-unprocessed','MP4 готов и отправка подтверждена'),
         ('video.ready-unprocessed',''))

    multi = video_mini_app.Progress(ctx.bot, OWNER, 'c'*32, card, (0, 22178))
    await multi.update('send', None, 1, can_pause=True)
    add('video.send-first-part', 'Отправка первой части', 'Дождаться MP4, покрывающего часть диапазона',
        (multi.message_text(multi.text), multi.keyboard), image='vod', family='video.progress')
    await multi.update('mux', None, 2, next_part=True)
    add('video.pipeline', 'Отправка и сборка следующей части',
        'Хватает ресурсов для подготовки второй части во время отправки первой',
        (multi.message_text(multi.text), multi.keyboard), image='vod', family='video.progress')
    await multi.update('hold', None, 2, next_part=True)
    add('video.pipeline-wait', 'Опережение приостановлено',
        'Следующий сегмент не помещается до подтверждения предыдущей части',
        (multi.message_text(multi.text), multi.keyboard), image='vod', family='video.progress')
    await multi.update('promote', None, 2)
    await multi.update('prepare', 31, 2)
    add('video.multi', 'Многочастная обработка', 'Дождаться подготовки следующего MP4',
        (multi.message_text(multi.text), multi.keyboard), image='vod')
    add('video.multi-part', 'Подтверждённая часть', 'Дождаться отправки части',
        (multi.caption(3600, 7200, 2), InlineKeyboardMarkup([[handlers_vod.vod_link_button(URL)]])), image='video')
    operation = {'id': 'c'*32, 'card': card, 'interval': [0, 22178],
                 'confirmed': [{'start':'0','end':'7200'}], 'sending': None, 'total': 2218}
    legacy = dict(operation, source=provider.source(hidden.identity, 'a'*64),
                  card=f'<b>VodVod · @{channel.login}</b>\n{hidden.title}', interval=[0, 300], confirmed=[])
    add('video.resume-hidden', 'Сохранённое скрытое видео', 'Открыть /video после обновления',
        (video_mini_app.recovery_text(legacy), video_mini_app.operation_actions(legacy)),
        image='hidden', family='video.resume')
    for key, title in [('video.resume','Продолжение после паузы'), ('video.reconcile','Уточнение отправки')]:
        add(key, title, 'Владелец отправляет /video',
            (video_mini_app.recovery_text(operation), video_mini_app.operation_actions(operation)))
        operation['sending'] = {'nonce':'c'*12, 'next':1440}
    closed = dict(operation, closed=True)
    add('video.closed', 'Закрытая задача с защищённым видеослотом', 'Закрыть задачу с неподтверждённой отправкой',
        (video_mini_app.recovery_text(closed), video_mini_app.operation_actions(closed)))
    add('video.manage-limit', 'Premium больше не действует', 'Открыть /video для ранее сохранённого диапазона',
        (video_mini_app.recovery_text(dict(operation, sending=None)) + '\n' + video_fragments.PREMIUM_LIMIT,
         video_mini_app.operation_actions(dict(operation, sending=None), can_resume=False)))
    add('video.manage-admin', 'Проверка защищённого слота', 'Владелец открывает /video resolve',
        (video_fragments.FENCED, video_mini_app.admin_actions(operation)))
    for key, title, message in [
        ('video.manage-idle','Нет скачивания видео','Бот не отправляет сообщение'),
        ('video.manage-busy','Чужая активная задача',video_mini_app.BUSY_CALLBACK_NOTICE),
        ('video.manage-fenced','Слот защищён',video_fragments.FENCED),
        ('video.manage-maintenance','Идёт обслуживание',video_fragments.MAINTENANCE),
        ('video.manage-unavailable','Сервис недоступен',video_fragments.UNAVAILABLE),
    ]:
        add(key, title, 'Видеозагрузчик', message, plain=True)
    add('video.wait','Ожидание видеослота','Нажать «Сообщить, когда освободится» в Mini App',
        video_mini_app.WAITING,plain=True)
    add('video.wait-expired','Срок ожидания истёк','Дождаться истечения 24 часов',
        video_mini_app.WAIT_EXPIRED,plain=True)
    limited = dict(operation, sending=None, stop_reason=video_mini_app.stop_reason(
        'Недостаточно доступной памяти. Продолжите позже через /video.'))
    add('video.resource-pause','Пауза из-за нехватки памяти','Дождаться остановки по лимиту ресурсов',
        (video_mini_app.recovery_text(limited),video_mini_app.operation_actions(limited)),image='vod')
    add('video.slot-open','Видеослот освободился','Дождаться нового текстового уведомления',
        video_mini_app.SLOT_OPEN,plain=True)
    add('video.saved-busy','Своя задача, слот занят','Вызвать /video, когда другой пользователь скачивает',
        (video_mini_app.recovery_text(dict(operation, sending=None))+'\n'+video_mini_app.BUSY_CALLBACK_NOTICE,
         video_mini_app.operation_actions(dict(operation, sending=None), can_resume=False)),image='vod')
    add('video.abandoned','Задача отменена','Окончательно отменить приостановленную задачу',
        multi.message_text(video_fragments.VIDEO_CANCELLED),image='vod')
    panel = ctx.application.bot_data[video_mini_app.KEY].admin
    panel.reset()
    add('admin.info','Администрирование','Отправить /admin как владелец',
        ('Администрирование', panel.keyboard()))
    for key, label, query in [
        ('premium', 'Управление Premium', ''),
        ('grant', 'Предоставление Premium', '@luna'),
        ('revoke', 'Отзыв Premium', '730102'),
        ('list', 'Активные Premium-пользователи', ''),
    ]:
        add('admin.'+key, label, 'Открыть единую Mini App Premium', label,
            frame=admin_app(query, list_revoke=key == 'list'), source='ресурсы Mini App с локальной имитацией API',
            family='admin.premium')
    for section, label in [('immunity', 'Иммунитет'), ('resources', 'Ресурсы')]:
        add('admin.'+section, label, 'Открыть из /admin', label,
            frame=admin_tools_frame(section), source='Mini App с синтетическими данными')
    for key, commands, name in [
        ('menu.public', telegram_menus.commands(), 'Меню пользователя и Premium'),
        ('menu.owner', telegram_menus.commands(owner=True), 'Меню владельца'),
        ('menu.public-video', telegram_menus.commands(video=True), 'Меню пользователя со скачиванием'),
        ('menu.owner-video', telegram_menus.commands(video=True, owner=True), 'Меню владельца со скачиванием'),
    ]:
        add(key, name, 'Открыть меню команд Telegram',
            '\n'.join(f'/{c.command} — {c.description}' for c in commands), plain=True)
    add('video.manage-active', 'Своя активная задача', 'Открыть /video во время подготовки',
        (multi.message_text(multi.text), multi.keyboard), family='video.progress')
    await multi.update('send', None, 1, can_pause=True)
    await multi.show_pause_requested(NS(done=lambda: False))
    add('video.send-pause-requested', 'Пауза запрошена', 'Приостановить отправку после текущего файла',
        (multi.message_text(multi.text), multi.keyboard), image='vod', family='video.progress')
    add('video.sent','Подтверждение отправки','Telegram подтвердил одиночный файл',
        progress.message_text(video_mini_app.result_text(video_fragments.SENT)),image='vod')
    edges.append(dict(start='video.ready',target='video.sent',label='Обновление карточки скачивания'))
    operation['confirmed'] = [{'start':'0','end':'7200'}, {'start':'7200','end':'22178'}]
    add('video.complete', 'Завершение видеооперации', 'Telegram подтвердил последнюю часть',
        video_mini_app.result_text(video_fragments._note(video_fragments.COMPLETED, operation)))
    for start, end, title in [
        ('input.video','video.manage-idle','Без скачивания бот молчит'),
        ('input.recover','video.closed','Собственная закрытая запись с защитой'),
        ('input.video','video.manage-active','Новая карточка, старая удаляется или теряет кнопки'),
        ('input.admin','admin.info','Владелец'),
        ('admin.info','admin.premium',handlers_admin.PREMIUM_BUTTON),
        ('admin.info','admin.immunity','🛡️ Иммунитет'),
        ('admin.info','admin.resources','📊 Ресурсы'),
        ('admin.premium','admin.grant','Найти пользователя без Premium'),
        ('admin.premium','admin.revoke','Найти пользователя с Premium'),
        ('admin.premium','admin.list','Активные пользователи на том же экране'),
        ('video.app','video.app-storyboard','Фрагмент с доступными кадрами'),
        ('video.app-busy','video.wait','Запросить уведомление, Mini App закроется после подписки'),
        ('video.wait','video.slot-open','Одно новое текстовое уведомление'),
        ('video.wait','video.wait-expired','Срок истёк, изменить сообщение об ожидании'),
        ('video.prepare','video.resource-pause','Недостаточно памяти, изменить ту же карточку'),
        ('video.manage-idle','video.saved-busy','Появилась сохранённая задача при занятом слоте'),
        ('video.saved-busy','video.resume','Слот свободен, обновить ту же карточку'),
        ('video.resume','video.abandoned','Отменить в этой же карточке'),
        ('video.app','video.app-fragment','Пресет, storyboard отсутствует'),
        ('video.app-free','video.prepare','Скачать до 5 минут'),
        ('video.app-short','video.prepare','Скачать короткий VOD'),
        ('video.app-premium','video.prepare','Скачать весь VOD'),
        ('video.app-saved','video.resume','Открыть /video'),
        ('video.app-busy','video.manage-busy','Слот занят'),
        ('video.prepare','video.manage-active','Открыть /video'),
        ('video.manage-active','video.resume','Остановить подготовку'),
        ('video.send-first-part','video.send-pause-requested','Приостановить'),
        ('video.send-pause-requested','video.resume','Отправка подтверждена, открыть /video'),
        ('video.resume','video.manage-limit','Доступ Premium отозван'),
        ('video.manage-fenced','video.manage-admin','Владелец проверяет слот'),
        ('video.manage-idle','video.app-free','Открыть карточку VOD'),
        ('video.app-fragment','video.app','Весь VOD'),
        ('video.prepare','video.preparing','Прогресс проверки сегментов'),
        ('video.preparing','video.mux','Сегменты готовы'),
        ('video.mux','video.verify','MP4 собран'),
        ('video.verify','video.send','Готов весь диапазон'),
        ('video.verify','video.send-first-part','Диапазон продолжится'),
        ('video.send-first-part','video.pipeline','Ресурсов для конвейера достаточно'),
        ('video.pipeline','video.multi','Telegram подтвердил предыдущую часть'),
        ('video.send-first-part','video.pipeline-wait','Свободное окно сегментов заполнено'),
        ('video.pipeline-wait','video.multi','Подтверждение и возврат дискового бюджета'),
        ('video.prepare','video.send-first-part','Диапазон продолжится'),
        ('video.send-first-part','video.multi','Telegram подтвердил часть 1'),
        ('video.send-first-part','video.reconcile','Сверить чат через /video'),
        ('video.app-fragment','video.prepare','Начать скачивание'),
        ('video.multi','video.multi-part','Часть отправлена'),
        ('video.multi-part','video.complete','Последняя часть'),
        ('video.multi','video.resume','Пауза и /video'),
        ('video.resume','video.multi','Возобновить в той же карточке'),
        ('video.error','video.reconcile','Сверить чат через /video'),
        ('video.reconcile','video.resume','Подтверждение доставленной части'),
        ('video.reconcile','video.closed','Закрыть задачу'),
    ]:
        edges.append(dict(start=start, target=end, label=title))

    from src.ui.callbacks import callback_notice

    group('service','Уведомления и доступ')
    for key, name, label, via in [
        ('notice.stale','Устаревшая кнопка',ui_labels.STALE_ACTION_NOTICE,'Нажать кнопку устаревшей карточки'),
        ('notice.processing','Чат уже обрабатывается',ui_labels.PROCESSING_NOTICE,'Повторить обработку активного VOD'),
        ('notice.pending','Действие выполняется',ui_labels.ACTION_PENDING_NOTICE,'Повторно нажать кнопку во время запроса'),
    ]:
        add(key,name,via,callback_notice(label),plain=True,source='общая подпись callback')
    add('notice.hidden-premium', 'Нужен Premium', 'Нажать «Скачать видео» без Premium на vod.hidden-free',
        callback_notice(handlers_vod_info.PREMIUM_NOTICE), plain=True, source='уведомление обработчика')
    add('notice.video-busy','Загрузчик занят','Нажать кнопку, когда видеослот занят',
        video_mini_app.BUSY_CALLBACK_NOTICE,plain=True,source='общая подпись callback')
    for start, target, label in (
        ('input.channel','list.loading','Имя распознано'),
        ('input.vod','vod.check','Ссылка распознана'),
        ('input.help','help.public','Обычный пользователь'),
        ('input.help','help.premium','Premium'),
        ('input.help','help.owner','Владелец'),
        ('input.start','entry.start','Вступительное сообщение'),
        ('input.history','history.page','История доступна'),
        ('history.page','history.legacy','Перейти к записи с файлами старого формата'),
        ('input.history','history.empty','Нет результатов'),
        ('input.cancel','chat.cancel-idle','Нет активных задач'),
        ('input.cancel','chat.cancelled','Задачи отменены'),
        ('input.all','batch.all','Владелец'),
        ('input.new','batch.all','Владелец'),
        ('input.all','batch.denied','Пользователь'),
        ('input.new','batch.denied','Пользователь'),
        ('list.loading','list.empty','Нет публичных VOD'),
        ('list.loading','list.missing','Канал не найден'),
        ('list.loading','list.single','До пяти записей'),
        ('list.page','list.middle','Вперёд, по страницам'),
        ('list.middle','list.last','Дойти до конца'),
        ('list.picker','list.picker-middle','Следующая группа'),
        ('list.picker-middle','list.picker-last','Следующая группа'),
        ('list.picker-last','list.last','Выбрать последнюю страницу'),
        ('list.page','vod.info','Дата, готового чата нет'),
        ('list.page','vod.offer-list','Дата, чат уже обработан'),
        ('list.page','vod.offer-incomplete','Дата, чат неполный'),
        ('list.page','vod.offer-public','Дата, обычный пользователь'),
        ('list.page-live','vod.live','Открыть LIVE'),
        ('vod.live','video.app-live','Скачать видео'),
        ('vod.live','video.app-live-free','Скачать видео без Premium'),
        ('vod.live','video.app-live-unavailable','Twitch не подтвердил диапазон'),
        ('video.app-live','video.prepare-live','Подтвердить доступный диапазон'),
        ('video.app-live-free','video.prepare-live','Подтвердить фрагмент'),
        ('video.prepare-live','video.send','MP4 готов'),
        ('list.page','vod.archive','Открыть архивную запись'),
        ('vod.info','list.page','Вернуться к списку'),
        ('vod.offer-list','list.page','Вернуться к списку'),
        ('vod.archive','list.page','Вернуться к списку'),
        ('vod.check','vod.offer-direct','Есть готовый чат'),
        ('vod.check','chat.queue','Новый VOD, нет свободного слота'),
        ('vod.check','chat.download','Новый VOD, свободный слот'),
        ('vod.check','vod.missing','Недоступен при проверке'),
        ('vod.info','chat.queue','Обработать чат, слот занят'),
        ('vod.info','chat.download','Обработать чат, слот свободен'),
        ('vod.offer-list','chat.download','Обработать чат заново'),
        ('vod.offer-direct','chat.download','Обработать чат заново'),
        ('vod.offer-list','result.ready','Получить готовый чат'),
        ('vod.offer-direct','result.ready','Получить готовый чат'),
        ('vod.offer-public','result.ready','Показать карточку чата'),
        ('vod.offer-premium','result.ready','Показать карточку чата'),
        ('vod.offer-complete','chat.download','Обработать чат'),
        ('list.page','vod.access-denied','Недоступный VOD без Premium'),
        ('vod.access-denied','list.page','Вернуться к списку'),
        ('vod.access-unknown','list.page','Вернуться к списку'),
        ('history.page','history.restricted','Недоступный VOD'),
        ('vod.offer-incomplete','result.incomplete','Получить неполный чат'),
        ('vod.offer-list','result.missing','HTML исчез до открытия'),
        ('chat.download','chat.restore-new','Отмена новой обработки'),
        ('chat.download','chat.restore-ready','Отмена повторной обработки'),
        ('chat.download','chat.timeout','Истёк тайм-аут'),
        ('chat.render','result.ready','HTML опубликован'),
        ('chat.restore-new','chat.download','Обработать чат'),
        ('chat.restore-ready','result.ready','Получить готовый чат'),
        ('chat.restore-ready-public','result.ready','Показать карточку чата'),
        ('batch.all','batch.failed','Архив не загрузился'),
        ('batch.all','batch.partial','Часть задач завершилась ошибкой'),
        ('batch.complete','list.page','Открыть список'),
        ('vod.info','video.app','Скачать видео'),
        ('vod.offer-list','video.app','Скачать видео'),
        ('vod.offer-direct','video.app','Скачать видео'),
        ('vod.offer-public','video.app-free','Скачать видео'),
        ('video.prepare','video.cancelled','Отмена подтверждена'),
        ('video.prepare','video.prepare-error','Ошибка подготовки MP4'),
        ('video.send','video.error','Отправка не подтверждена'),
    ):
        edges.append(dict(start=start,target=target,label=label))

    return dict(groups=groups,cards=cards,edges=edges)


class TelegramHTML(HTMLParser):
    """Convert supported Telegram markup to static content without active links."""
    TAGS = dict(b='b', strong='b', i='i', em='i', code='code', pre='pre', s='s', u='u', a='span')

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, value):
        self.parts.append(html.escape(value))

    def handle_starttag(self, name, attrs):
        if name in self.TAGS:
            tag = self.TAGS[name]
            self.parts.append(f'<{tag} class="link">' if name=='a' else f'<{tag}>')

    def handle_endtag(self, name):
        if name in self.TAGS:
            self.parts.append(f'</{self.TAGS[name]}>')


def verify(data):
    ids = [card['id'] for card in data['cards']]
    assert len(ids) == len(set(ids)), 'Duplicate card IDs'
    assert len({g['id'] for g in data['groups']}) == len(data['groups'])
    assert len({(e['start'], e['target']) for e in data['edges']}) == len(data['edges'])
    assert all(e['start'] in ids and e['target'] in ids and e['label'] for e in data['edges'])
    assert all(card['via'] and (card['text'] or card['frame']) for card in data['cards'])
    assert not any('<code>' in b for c in data['cards'] for row in c['buttons'] for b in row)
    for key in ('vod.info','chat.queue','chat.download','result.ready','history.page','batch.all','video.prepare','video.ready'):
        body = next(card['text'] for card in data['cards'] if card['id']==key)
        assert '<code>06:09:38</code>' in body and '2026 <code>00:04</code> UTC' in body, key


def admin_app(query, *, list_revoke=False):
    """Embed the deployed static Mini App with a local, synthetic API."""
    folder = ROOT / 'src' / 'mini_app'
    template = (folder / 'admin.tpl').read_text(encoding='utf8')
    style = (folder / 'admin.css').read_text(encoding='utf8')
    script = (folder / 'admin.js').read_text(encoding='utf8')
    fixture = r"""
const initialQuery = __QUERY__;
const listRevoke = __LIST_REVOKE__;
const people = [
    {id:'730101', username:'luna', premium:false},
    {id:'730102', username:'marek', premium:true},
    {id:'730104', username:null, premium:false},
];
const fixtureLaunch = 'fixture';
Object.defineProperty(window, 'Telegram', {value:{WebApp:{
    initData: 'fixture', ready(){}, expand(){}, close(){ document.body.hidden = true; }
}}});
let chosen = null;
window.fetch = async (_, options) => {
    const input = JSON.parse(options.body);
    let result;
    if (input.action === 'list') result = {
        users:people.filter(user => user.premium).map(user => ({...user, username:null, lastUsername:user.username})),
        next:null
    };
    if (input.action === 'lookup') {
        const key = input.query.trim().replace(/^@/, '').toLowerCase();
        chosen = people.find(user => user.username === key || user.id === key);
        if (!chosen) result = {error:key === 'zorya' ? 'ambiguous' : key === 'oldname' ? 'rename' : 'unknown'};
        else result = {user:{...chosen}, confirm:'preview', operation:chosen.premium ? 'revoke' : 'grant'};
    }
    if (input.action === 'confirm' && chosen && input.confirm === 'preview') {
        chosen.premium = !chosen.premium;
        result = {user:chosen, status:chosen.premium ? 'granted' : 'revoked'};
    }
    return {ok:!!result && !result.error, json:async () => result || {error:'invalid'}};
};
if (listRevoke) {
    const list = document.getElementById('premium-list');
    const observe = new MutationObserver(() => {
        const revoke = list.querySelector('button.danger');
        if (revoke && !revoke.disabled) {
            observe.disconnect();
            revoke.click();
        }
    });
    observe.observe(list, {childList:true});
}
if (initialQuery) window.addEventListener('load', () => {
    const result = document.getElementById('search-result');
    const observe = new MutationObserver(() => {
        const action = result.querySelector('button');
        if (action && !action.disabled) {
            observe.disconnect();
            action.click();
        }
    });
    observe.observe(result, {childList:true});
    document.getElementById('identity').value = initialQuery;
    // The canvas iframe disallows native form submission.
    document.getElementById('search-form').dispatchEvent(new Event('submit', {cancelable:true}));
});
"""
    script = "(() => {\n" + script + "\n})();"
    # srcdoc and file URLs can reject relative History API writes. Supply the
    # synthetic launch in the asset copy; the deployed script is unmodified.
    script = script.replace("new URLSearchParams(location.search).get('launch')", "fixtureLaunch")
    return (template.replace('<link rel="stylesheet" href="admin.css">', '<style>' + style + '</style>')
            .replace('<script src="https://telegram.org/js/telegram-web-app.js" defer></script>', '')
            .replace('<script src="admin.js" defer></script>', '')
            .replace('</body>', '<script>' + fixture.replace('__QUERY__', json.dumps(query)).replace('__LIST_REVOKE__', json.dumps(list_revoke)) + script + '</script></body>'))


def admin_tools_frame(section):
    folder = ROOT / 'src' / 'mini_app'
    template = (folder / 'admin_tools.tpl').read_text(encoding='utf8')
    style = (folder / 'admin.css').read_text(encoding='utf8')
    script = (folder / 'admin_tools.js').read_text(encoding='utf8')
    script = script.replace("location.pathname.split('/').at(-1)", json.dumps(section))
    script = script.replace("new URLSearchParams(location.search).get('launch')", "'fixture'")
    mock = """
window.Telegram = {WebApp:{initData:'fixture', ready(){}, expand(){}}};
const GIB = 1024 ** 3;
window.fetch = async (_, options) => {
    const action = JSON.parse(options.body).action;
    const result = action === 'metrics' ? {
        disk:{total:50*GIB, used:25*GIB, available:23*GIB}, disk_warning:21*GIB, disk_target:22*GIB,
        memory:{total:8*GIB, used:3*GIB, available:5*GIB, free:2*GIB},
        video:[{kind:'shared',minimum:19*GIB,available:23*GIB}],
        video_memory:{processing:180,sending:220,overlap:300,speculation:350}
    } : action === 'list' ? {
        channels:[{id:'730101',login:'luna'},{id:'730102',login:'marek'}], next:null
    } : action === 'remove' ? {id:JSON.parse(options.body).id,protected:true,confirm:'fixture'}
      : {id:'730103',login:'sol',protected:false,confirm:'fixture'};
    return {ok:true, json:async () => result};
};
"""
    return (template.replace('<link rel="stylesheet" href="admin.css">', '<style>'+style+'</style>')
            .replace('<script src="https://telegram.org/js/telegram-web-app.js" defer></script>', '')
            .replace('<script src="admin_tools.js" defer></script>', '')
            .replace('</body>', '<script>'+mock+script+'</script></body>'))


async def collect():
    with ExitStack() as stack:
        for target in ('socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo','sqlite3.connect'):
            stack.enter_context(patch(target, side_effect=blocked))
        stack.enter_context(patch('src.config.get_admin_user_id',return_value=OWNER))
        stack.enter_context(patch('src.database.db_privileges.has_access',side_effect=lambda user: user == OWNER + 2))
        stack.enter_context(patch('src.chat_access.read_notice', AsyncMock(return_value=None)))
        stack.enter_context(patch('src.chat_access.start_notice', AsyncMock(return_value=None)))
        data = await catalog()
    verify(data)
    return data


def sample_scene():
    """Synthetic 16:9 game landscape. Never embed an actual hidden frame."""
    from io import BytesIO
    from PIL import Image, ImageDraw
    image = Image.new('RGB', (640, 360))
    draw = ImageDraw.Draw(image)
    for y in range(360):
        draw.line((0, y, 640, y), fill=(32 + y//2, 31 + y//4, 84 + y//5))
    draw.ellipse((372, 54, 466, 148), fill='#ffe3aa')
    for y, color, peaks in [
            (207, '#534883', [25, 84, 48, 121, 51, 4, 96, 63, 34]),
            (249, '#302d56', [102, 82, 15, 55, 28, 59, 84, 146, 49]),
            (302, '#161a33', [91, 62, 14, 5, 7, 21, 31, 68, 88])]:
        draw.polygon([(0, 360)] + [(i*80, y-h) for i, h in enumerate(peaks)] + [(640, 360)], color)
    for x in range(0, 640, 13):
        y = 310 - int(abs(x-300)*.24)
        h = 24 + (x*31 % 52)
        draw.polygon([(x-15, y), (x, y-h), (x+15, y)], '#161a33')
    with BytesIO() as out:
        image.save(out, 'PNG')
        return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()


def main():
    data = asyncio.run(collect())
    for card in data['cards']:
        parser = TelegramHTML()
        parser.feed(card['text'])
        card['text'] = ''.join(parser.parts)
    data['assets'] = {key: 'data:image/png;base64,'+base64.b64encode((ASSETS / name).read_bytes()).decode()
                      for key,name in [('vod','vod.png'),('live','live-vod.png'),('hidden','hidden-vod.png')]}
    data['assets']['scene'] = sample_scene()
    revision = subprocess.check_output(['git','rev-parse','--short=12','HEAD'], cwd=ROOT,text=True).strip()
    dirty = subprocess.check_output(['git','status','--porcelain'],cwd=ROOT,text=True).strip()
    data['version'] = revision + (' + локальные изменения' if dirty else '')
    data['counts'] = dict(cards=len(data['cards']),groups=len(data['groups']),edges=len(data['edges']),
                          variants=sum(n-1 for n in Counter(c['family'] for c in data['cards']).values()))
    raw = json.dumps(data,ensure_ascii=False).replace('<','\\u003c')
    page = Path(__file__).with_name('canvas.tpl').read_text(encoding='utf8')
    OUTPUT.parent.mkdir(parents=True,exist_ok=True)
    OUTPUT.write_text(page.replace('__ATLAS_DATA__', raw),encoding='utf8')
    print(f'{OUTPUT}\n{data["counts"]}')


if __name__ == '__main__':
    main()
