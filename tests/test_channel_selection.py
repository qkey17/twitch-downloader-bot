"""Shared Telegram and Twitch fixtures for current list and VOD input tests."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from telegram.error import BadRequest

from src.handlers import handlers_channel_vods as channel
from src.vod_list import VodListBrowser
from src.twitch_api.videos import ArchiveVod, TwitchUser


class ChannelSelectionTests:
    def _setupAsyncioRunner(self):
        self._asyncioRunner = asyncio.Runner(debug=True, loop_factory=asyncio.SelectorEventLoop)

    def setUp(self):
        self.now = 1000.0
        self.browser = VodListBrowser(clock=lambda: self.now)
        self.http = object()
        self.tasks = []
        self.app = SimpleNamespace(bot_data={'aiohttp': self.http, channel._STORE_KEY: self.browser},
                                   create_task=Mock(side_effect=self.task))
        self.context = self.context_for_user()
        self.next_message_id = 100
        self.messages = []
        self.ready = Mock(return_value=None)
        self.metadata = AsyncMock(return_value=SimpleNamespace(length_seconds=60))
        self.runner = AsyncMock()
        archive = ArchiveVod('123456789', '123', 'channel', 'Channel', 'Title',
                             '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '1m',
                             'https://www.twitch.tv/videos/123456789', '', 'public')
        for target, value in (
            ('src.twitch_api.videos.fetch_user_by_login', AsyncMock(return_value=TwitchUser('123', 'channel', 'Channel'))),
            ('src.twitch_api.videos.fetch_archive_vods', AsyncMock(return_value=([archive], None))),
            ('src.handlers.handlers_vod.results.get_ready_result', self.ready),
            ('src.handlers.handlers_vod_info.lookup', lambda vod_id: self.ready(vod_id)),
            ('src.channel_archive.candidates', Mock(return_value=[])),
            ('src.handlers.handlers_vod.get_client_id', Mock(return_value='mock-client')),
            ('src.handlers.handlers_vod.fetch_vod_meta', self.metadata),
            ('src.handlers.handlers_vod._runner', self.runner),
            ('src.ui.result_preview.fetch_video_thumbnail', AsyncMock(return_value='')),
            ('src.handlers.handlers_vod._build_card', Mock(return_value=('Existing VOD card', None))),
            ('src.handlers.handlers_vod.HTML_PUBLISH_MODE', 'public'),
            ('src.config.HISTORY_ENABLED', False),
            ('src.config.get_admin_user_id', Mock(return_value=7)),
            ('src.database.db_privileges.has_access', Mock(return_value=False)),
            ('src.chat_access.visibility', AsyncMock(return_value=True)),
            ('src.chat_access.start_notice', AsyncMock(return_value=None)),
            ('sqlite3.connect', Mock(side_effect=AssertionError('User DB accessed'))),
            ('src.twitch_api.gql_fetch_comments', Mock(side_effect=AssertionError('Chat API called'))),
        ):
            patched = patch(target, value)
            patched.start()
            self.addCleanup(patched.stop)

    def context_for_user(self):
        async def edit(**kw):
            message = self.telegram_messages[kw.pop('message_id')]
            kw.pop('chat_id')
            return await message.edit_text(**kw)
        return SimpleNamespace(application=self.app, user_data={},
                               bot=SimpleNamespace(send_photo=AsyncMock(side_effect=BadRequest('Unsupported static fixture photo')),id=42,token='123:synthetic-card-test-key',edit_message_text=AsyncMock(side_effect=edit), edit_message_caption=AsyncMock(),send_message=AsyncMock(),
                                   edit_message_media=AsyncMock(side_effect=BadRequest('Synthetic text fallback'))))

    def task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def message(self, number=20, text=''):
        async def reply(*args, **kwargs):
            self.next_message_id += 1
            result = self.message(self.next_message_id)
            self.messages.append((result, args, kwargs))
            return result
        result = SimpleNamespace(chat_id=10, message_id=number, text=text,
                               reply_photo=AsyncMock(side_effect=BadRequest('Unsupported static fixture photo')),reply_text=AsyncMock(side_effect=reply), edit_text=AsyncMock(), delete=AsyncMock())
        if not hasattr(self, 'telegram_messages'):
            self.telegram_messages = {}
        self.telegram_messages[number] = result
        return result

    def update(self, data, message=None, owner=7):
        return SimpleNamespace(callback_query=SimpleNamespace(data=data, message=message or self.message(), answer=AsyncMock()),
                               effective_user=SimpleNamespace(id=owner))

    def ready_result(self):
        return {'vod_id': '123456789', 'cache_id': 1, 'meta': {'title': 'Title'}, 'stats': {},
                'html_ref': 'https://public.invalid/public_html/chat_'+'a'*32+'.html'}
