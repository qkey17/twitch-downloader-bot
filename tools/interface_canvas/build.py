"""Generate a local Telegram interface reference from the current TCD checkout."""
import ast
import asyncio
import base64
from collections import Counter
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
from src import admin_access, admin_batch, video_mini_app
from src.channel_browser import BrowseView
from src.handlers import handlers_chat, handlers_cmd, handlers_input, handlers_vod, handlers_vod_info
from src.twitch_api.videos import ArchiveVod, TwitchUser
from src.ui import ui_history, ui_labels
from src.ui.ui_channel_vods import build_channel_vod_card
from src.ui.ui_keyboards import build_format_keyboard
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
    bot = NS(token='canvas-fixture', id=42)
    app = NS(bot=bot, bot_data={}, running=True)
    app.bot_data[video_mini_app.KEY] = video_mini_app.MiniApp(app, 'https://example.invalid/vod-fragment/')
    return NS(application=app, bot=bot, user_data={})


def rows(markup):
    result = [[button.text for button in row] for row in markup.inline_keyboard] if markup else []
    assert not any('<code>' in text for row in result for text in row)
    return result


def mini_app():
    """Use the real Mini App template, style and script against an inert local adapter."""
    folder = ROOT / 'src' / 'mini_app'
    template = (folder / 'index.tpl').read_text(encoding='utf8')
    css = (folder / 'app.css').read_text(encoding='utf8')
    js = (folder / 'app.js').read_text(encoding='utf8').replace('</script', '<\\/script')
    template = template.replace('<link rel="stylesheet" href="app.css">', f'<style>{css}</style>')
    template = template.replace('<script defer src="https://telegram.org/js/telegram-web-app.js?65"></script>', '')
    template = template.replace('<script defer src="app.js"></script>', '')
    assert 'src=' not in template
    adapter = '''
window.Telegram = {WebApp:{initData:'offline fixture',close(){}}};
window.fetch = async () => ({ok:true,status:200,json:async () => ({
duration:22178,qualities:[{id:0,label:'1080p60',bandwidth:4500000}],session:'offline',maxBytes:524288000,maxDuration:600
})});
'''
    # Location search is empty for srcdoc. Provide fixture launch only in this rendering.
    before = "new URLSearchParams(location.search)"
    assert before in js
    js = js.replace(before, "new URLSearchParams('?vod=123456789.offline')")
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

    group('entry', 'Команды и ввод')
    for key, role, name in [('help.public', None, 'Справка'), ('help.premium', 'premium', 'Справка Premium'),
                            ('help.owner', 'owner', 'Справка владельца')]:
        with patch.object(handlers_cmd, 'role', return_value=role):
            await handlers_cmd.help_command(update, ctx)
        add(key, name, '/start или /help в личном чате', captured(message.reply_text.await_args),
            family='help', source='ответ обработчика')
    await handlers_cmd.about_command(update, ctx)
    add('entry.about', 'О боте', '/about', captured(message.reply_text.await_args), source='ответ обработчика')
    add('entry.commands', 'Меню команд', 'Открыть меню команд Telegram',
        '\n'.join(f'/{c.command}   {c.description}' for c in admin_access.public_commands()), plain=True)
    add('entry.invalid', 'Неизвестный ввод', 'Отправить неподдерживаемый запрос',
        handlers_input._INVALID, plain=True, source='константа обработчика')
    add('entry.busy', 'Повторный ввод', 'Отправить запрос, пока предыдущий проверяется',
        handlers_input._BUSY, plain=True, source='константа обработчика')

    group('browse', 'Канал и списки VOD')
    channel = TwitchUser('55', 'sever_demo', 'sever_demo')
    empty = BrowseView('empty', channel=channel)
    add('list.loading', 'Поиск записей', 'Отправить имя канала', literals('src/handlers/handlers_channel_vods.py',
        'Загрузка VODs канала…'), image='vod', source='строка обработчика')
    fixture = ArchiveVod(VOD, '55', channel.login, channel.display_name, META['title'],
                         META['created_at'], META['created_at'], '6h9m38s', URL, '', 'public')
    batch = [replace(fixture, id=str(int(VOD)+n), created_at=f'2026-10-{30-n%9:02}T00:04:00Z') for n in range(30)]
    compact, _ = _compact_batch(batch)
    listing = ListView('ready', session_id='a'*16, revision=1, channel=channel, items=tuple(compact),
                       page_count=6, complete=True, has_next=True)
    add('list.page', 'Страница записей', 'У канала есть доступные записи', build_list(listing), image='vod')
    add('list.page-live', 'Список с LIVE', 'Первый VOD относится к активной трансляции',
        build_list(replace(listing, live_vod_ids={VOD})), image='vod', family='list.page')
    add('list.picker', 'Выбор страницы', 'Нажать номер страницы', build_list(replace(listing, grid=True, page_count=24)), image='vod')
    frontier = replace(listing, page=5, position=25, complete=False, has_next=False)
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

    with patch('src.ui.live_status.observe', AsyncMock(return_value=None)), \
         patch.object(handlers_chat, 'render_card', render), \
         patch.object(handlers_chat, 'resolve_preview', AsyncMock(return_value=None)):
        for key, title, ready, back in [
            ('vod.offer-list','Выбор из списка',READY,'ui:vl:fixture:back'),
            ('vod.offer-direct','Выбор по ссылке',READY,None),
            ('vod.offer-public','Выбор без прав владельца',READY,'ui:vl:fixture:back'),
            ('vod.offer-incomplete','Неполный готовый чат',dict(READY, meta=dict(META, captured_during_live=True)),'ui:vl:fixture:back'),
        ]:
            ordinary = key == 'vod.offer-public'
            with patch.object(video_mini_app.video_fragments, 'available', return_value=not ordinary):
                await handlers_chat.offer_chat(message, ctx, OWNER+int(ordinary), ready, lambda: True, back)
            choice = ctx.user_data['chat_choice']
            via = 'Открыть ранее обработанный VOD обычным пользователем' if ordinary else 'Открыть ранее обработанный VOD'
            add(key, title, via, (choice['text'], choice['keyboard']),
                image='vod', family='vod.offer', source='ответ обработчика')
        await handlers_vod._offer_ready(message, ctx, READY, owner_id=OWNER)
        add('vod.offer-legacy', 'Выбор на текстовой карточке', 'Открыть ранее обработанный VOD из текстового сценария',
            captured(message.reply_text.await_args), family='vod.offer', source='ответ обработчика')
    add('vod.format-legacy','Подтверждение формата','Открыть унаследованное подтверждение выбора VOD',
        (handlers_vod._FORMAT_PROMPT_TEXT,build_format_keyboard()),source='строка и клавиатура обработчика')
    add('vod.missing', 'Запись недоступна', 'Открыть недоступный ID',
        literals('src/handlers/handlers_vod.py','VOD не найден или недоступен.'), plain=True, source='строка обработчика')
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
    add('chat.cancel-idle','Нет активных обработок','Отправить /cancel без задач',
        literals('src/handlers/handlers_cmd.py','Нет активных обработок'), plain=True, source='строка обработчика')
    add('chat.cancelled','Отмена завершена','Вызвать /cancel во время задачи',
        literals('src/handlers/handlers_cmd.py','Ваши текущие и ожидающие обработки отменены'),plain=True,source='строка обработчика')
    add('chat.timeout','Время вышло','Дождаться ошибки тайм-аута VOD',
        literals('src/handlers/handlers_vod.py','Время ожидания истекло. Повторите попытку позже.'),plain=True,source='строка обработчика')
    link(('chat.queue','Слот освободился'),('chat.download','Сообщения получены'),('chat.render',''))

    group('result','Готовые результаты и история')
    item = dict(META, **STATS, vod_id=VOD, vod_url=URL, fmt='html_online', html_url=REF, history_id=42)
    with patch('src.ui.live_status.observe', AsyncMock(return_value=None)), \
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
        add('history.page','История результатов','Открыть /history',
            (body,vod_actions(ctx,OWNER,OWNER,combined,ready=READY)),image='vod')
        with patch.object(ui_history.config, 'HISTORY_ENABLED', True):
            legacy_cards, legacy_nav = ui_history.build_history_page(
                [dict(item, fmt='txt', html_url=None)], page=0, per_page=1, total_items=3)
        old_text, old_keys = legacy_cards[0]
        add('history.legacy','История с файлами','Открыть старую запись истории с сохранёнными файлами',
            (old_text,InlineKeyboardMarkup(list(old_keys.inline_keyboard)+list(legacy_nav.inline_keyboard))),image='vod',
            family='history.page')
        add('history.files-legacy','Возврат после отправки файлов','Нажать «Получить файлы» у старой записи',
            (old_text,vod_actions(ctx,OWNER,OWNER,old_keys)),image='vod',family='history.files')
        add('history.files','Карточка файлов','Открыть файлы сохранённого результата',
            (body,vod_actions(ctx,OWNER,OWNER,keys,ready=READY)),image='vod',source='фабрика истории и готового результата')
    add('history.empty','Пустая история','Открыть /history без результатов',
        literals('src/history/history_view.py','История пуста.'),plain=True,source='строка обработчика')
    add('result.missing','Готовый чат недоступен','Открыть отсутствующий сохранённый файл',
        ui_labels.READY_UNAVAILABLE,plain=True,source='общая подпись')
    link(('result.ready','/history'),('history.page',''))
    link(('history.legacy','Получить файлы'),('history.files-legacy',''))

    group('batch','Пакетная обработка')
    transport = NS(chat_id=OWNER, message_id=41, edit_caption=AsyncMock(), edit_text=AsyncMock())
    run = admin_batch.Batch(OWNER,ctx,message=transport,channel=META['channel'],channel_login=META['channel'],
                            total=8,index=2,photo=True)
    await run.summary('',detail=_build_progress_card(META,URL,420,39,False))
    add('batch.all','Пакет all / new','Отправить sever_demo all или sever_demo new с правами Premium',
        captured(transport.edit_caption.await_args),image='vod',family='batch.progress',source='перехваченная подпись')
    for key, title, value, terminal in [
        ('batch.stopping','Пакет останавливается','Остановка обработки…',False),
        ('batch.failed','Пакетная ошибка','⚠️ Не удалось загрузить полный список записей',True),
        ('batch.skipped','Результат уже готов','Готовый чат уже доступен',False),
        ('batch.complete','Пакет завершён','✅ Массовая обработка завершена',True),
        ('batch.partial','Пакет завершён с ошибками','⚠️ Обработка завершена с ошибками',True),
    ]:
        transport = NS(chat_id=OWNER, message_id=41, edit_caption=AsyncMock(), edit_text=AsyncMock())
        run = admin_batch.Batch(OWNER,ctx,message=transport,channel=META['channel'],channel_login=META['channel'],photo=True)
        run.cancelled = key=='batch.stopping'
        await run.summary(literals('src/admin_batch.py',value),terminal=terminal)
        add(key,title,'Отправить пакетную команду и дождаться указанного состояния',
            captured(transport.edit_caption.await_args),image='vod',source='перехваченная подпись')

    link(('batch.all','Готово'),('batch.complete',''))
    link(('batch.all','Отмена'),('batch.stopping',''))

    group('video','Фрагмент видео')
    add('video.app','Выбор фрагмента','Владелец нажимает «Скачать фрагмент»', '',
        frame=mini_app(),source='исходный Mini App с локальными тестовыми данными')
    with patch('src.ui.html_file_action.lookup',return_value=READY), \
         patch('src.database.db_results._payload',return_value=(META,STATS)):
        card = video_mini_app.video_card(VOD, META)
    progress = video_mini_app.Progress(ctx.bot,OWNER,'a'*32,card,(7066,7106))
    add('video.prepare','Подготовка MP4','Подтвердить допустимый диапазон в Mini App',
        (progress.message_text(progress.text),progress.keyboard),image='vod')
    progress.edit = AsyncMock()
    await progress.update('send',None)
    add('video.send','Отправка видео','Дождаться подготовки MP4',
        (progress.message_text(progress.text),progress.keyboard),
        image='vod',family='video.progress')
    add('video.ready','Отправленный фрагмент','Дождаться подтверждённой отправки',
        (progress.caption(7066,7108),InlineKeyboardMarkup([[handlers_vod.vod_link_button(URL)]])),image='video')
    add('video.error','Отправка не подтверждена','Получить неопределённый результат отправки',
        '⚠️ '+literals('src/video_fragments.py','Не удалось подтвердить отправку. Проверьте чат перед повторной попыткой.'),
        plain=True,source='строка отправителя и оформление процесса')
    link(('video.app','Скачать фрагмент'),('video.prepare','MP4 готов'),('video.send','Telegram подтвердил'),('video.ready',''))

    group('service','Уведомления и доступ')
    for key, name, label, via in [
        ('notice.stale','Устаревшая кнопка',ui_labels.STALE_ACTION_NOTICE,'Нажать кнопку устаревшей карточки'),
        ('notice.processing','Чат уже обрабатывается',ui_labels.PROCESSING_NOTICE,'Повторить обработку активного VOD'),
        ('notice.pending','Действие выполняется',ui_labels.ACTION_PENDING_NOTICE,'Повторно нажать кнопку во время запроса'),
    ]:
        add(key,name,via,label,plain=True,source='общая подпись callback')
    add('premium.syntax','Справка управления Premium','Отправить /premium без аргументов от владельца',
        admin_access.premium_instructions(),plain=True)
    for key, title, expected in [('premium.add','Premium предоставлен','Premium предоставлен'),
                                  ('premium.remove','Premium отозван','Premium отозван'),
                                  ('premium.empty','Пустой список Premium','Список Premium пуст')]:
        add(key,title,'Выполнить соответствующую команду владельца',
            literals('src/handlers/handlers_admin.py',expected),plain=True,source='строка обработчика')

    link(('list.page','Выбрать дату'),('vod.info','Обработать чат'),('chat.queue',''))
    link(('chat.render','Результат готов'),('result.ready',''))
    link(('vod.offer-list','Скачать фрагмент'),('video.app',''))
    link(('vod.offer-direct','Скачать фрагмент'),('video.app',''))
    link(('vod.offer-list','Получить готовый чат'),('result.ready',''))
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


async def collect():
    with ExitStack() as stack:
        for target in ('socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo','sqlite3.connect'):
            stack.enter_context(patch(target, side_effect=blocked))
        stack.enter_context(patch.object(video_mini_app.video_fragments, 'available', return_value=True))
        stack.enter_context(patch('src.config.get_admin_user_id',return_value=OWNER))
        data = await catalog()
    verify(data)
    return data


def main():
    data = asyncio.run(collect())
    for card in data['cards']:
        parser = TelegramHTML()
        parser.feed(card['text'])
        card['text'] = ''.join(parser.parts)
    data['assets'] = {key: 'data:image/png;base64,'+base64.b64encode((ASSETS / name).read_bytes()).decode()
                      for key,name in [('vod','vod.png'),('live','live-vod.png')]}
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
