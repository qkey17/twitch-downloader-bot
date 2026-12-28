"""Automatic text reuse the existing VOD/browser flows."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_channel_selection as fixture
from src.handlers import handlers_input as inputs, handlers_cmd as commands, handlers_vod as vod
from src.handlers.handlers_state import (
    begin_download, finish_download, is_cancelled,
)
from src.twitch_api import videos
from src.twitch_api.client import TwitchAPIError


class InputRoutingTests(unittest.IsolatedAsyncioTestCase):
    _setupAsyncioRunner = fixture.ChannelSelectionTests._setupAsyncioRunner
    def setUp(self):
        fixture.ChannelSelectionTests.setUp(self)
    asyncTearDown = fixture.ChannelSelectionTests.asyncTearDown
    context_for_user = fixture.ChannelSelectionTests.context_for_user
    task = fixture.ChannelSelectionTests.task
    message = fixture.ChannelSelectionTests.message
    callback = fixture.ChannelSelectionTests.update
    def ready_result(self):
        return dict(fixture.ChannelSelectionTests.ready_result(self), id='a'*32)

    def request(self, text='', *, owner=7, number=None):
        if number is None:
            self.incoming_id=getattr(self,'incoming_id',19)+1
            number=self.incoming_id
        message = self.message(number, text)
        return SimpleNamespace(message=message, effective_message=message,
                               effective_user=SimpleNamespace(id=owner))

    def assert_no_input_mode(self):
        self.assertNotIn('text_input_wait', self.context.user_data)
        self.assertNotIn('text_input_menu', self.context.user_data)

    def assert_instruction(self, message):
        options = message.reply_text.await_args.kwargs
        self.assertNotIn('reply_markup', options)
        self.assertTrue(options['link_preview_options'].is_disabled)
        self.assert_no_input_mode()

    async def test_ordinary_input_never_claims_a_batch(self):
        from src import admin_batch
        for text, kind in (('all', 'channel'), ('new', 'channel'), ('last', 'channel'), ('channel', 'channel'),
                           ('https://twitch.tv/channel', 'channel'), ('123', 'vod'),
                           ('https://twitch.tv/videos/123', 'vod')):
            with self.subTest(text=text), patch.object(inputs, '_dispatch', AsyncMock()) as dispatch, \
                    patch.object(admin_batch, 'start_batch') as batch:
                await inputs.text_input(self.request(text), self.context)
                self.assertEqual(kind, dispatch.await_args.args[-1].kind)
                batch.assert_not_called()

    async def test_removed_last_modifier_does_not_route(self):
        for text in ('fixture_channel last', 'https://www.twitch.tv/fixture_channel LAST',
                     'https://twitch.tv/videos/123 last'):
            with self.subTest(text=text), patch.object(inputs, '_dispatch', AsyncMock()) as dispatch:
                update = self.request(text)
                await inputs.text_input(update, self.context)
                self.assertIn('/help', update.message.reply_text.await_args.args[0])
                dispatch.assert_not_awaited()

    async def test_text_for_vod_starts_the_selected_record(self):
        for text in ('https://twitch.tv/videos/123456789', '123456789'):
            with self.subTest(text=text):
                self.context = self.context_for_user()
                self.metadata.reset_mock()
                self.runner.reset_mock()
                self.messages.clear()
                update = self.request(text)
                await inputs.text_input(update, self.context)
                self.metadata.assert_awaited_once_with(self.http, 'mock-client', '123456789')
                self.assertNotIn(inputs._ROUTE, self.context.user_data)
                self.assert_no_input_mode()
                await asyncio.gather(*self.tasks)
                self.assertEqual('123456789', self.runner.await_args.kwargs['vod_id'])

    async def test_direct_saved_chat_unknown_or_removed_never_starts(self):
        from src.chat_access import UNAVAILABLE, UNKNOWN
        self.ready.return_value = self.ready_result()
        for text, status, notice in (('123456789', False, UNAVAILABLE),
                                     ('https://www.twitch.tv/videos/123456789', None, UNKNOWN)):
            with patch('src.chat_access.visibility', AsyncMock(return_value=status)):
                update = self.request(text, owner=8)
                self.assertEqual('denied', await inputs.text_input(update, self.context))
                self.assertIn(notice, self.context.bot.edit_message_text.await_args.kwargs['text'])
        self.runner.assert_not_awaited()
        self.metadata.assert_not_awaited()

    async def test_text_for_channels_use_real_browser_and_owned_tasks(self):
        for text in ('fixture_channel', 'https://www.twitch.tv/ChAnNeL', 'https://twitch.tv/channel',
                     'https://m.twitch.tv/channel/?tt_medium=mobile_web_share',
                     'https://twitch.tv/channel?sr=a', 'twitch://stream/channel', 'twitch://open?channel=channel'):
            with self.subTest(text=text):
                self.context = self.context_for_user()
                videos.fetch_user_by_login.reset_mock()
                self.app.create_task.reset_mock()
                update = self.request(text)
                result = await inputs.text_input(update, self.context)
                self.assertEqual('ready', result.status)
                login = 'fixture_channel' if text == 'fixture_channel' else 'channel'
                videos.fetch_user_by_login.assert_awaited_once_with(self.http, login)
                self.app.create_task.assert_called_once()
                self.metadata.assert_not_awaited()
                self.assertNotIn('vod_pending', self.context.user_data)
                self.assertNotIn(inputs._ROUTE, self.context.user_data)
                self.assert_no_input_mode()

    async def test_extra_arguments_and_unknown_text_are_not_partial_matches(self):
        for text in ('unrecognized input text', 'https://example.invalid/videos/123', 'https://clips.twitch.tv/Slug'):
            with self.subTest(text=text):
                update = self.request(text)
                await inputs.text_input(update, self.context)
                self.assertIn('Не удалось распознать', update.message.reply_text.await_args.args[0])
                self.assertEqual({}, self.context.user_data)
        self.metadata.assert_not_awaited()
        videos.fetch_user_by_login.assert_not_awaited()

    async def test_start_and_help_are_stateless_and_disable_link_previews(self):
        for command in (commands.start_command, commands.help_command):
            with self.subTest(command=command.__name__):
                update = self.request(owner=8)
                await command(update, self.context)
                self.assert_instruction(update.message)
                text = update.message.reply_text.await_args.args[0]
                self.assertNotIn('Выбери действие', text)
                self.assertEqual({}, self.context.user_data)
        text = self.messages[-1][1][0]
        self.assertIn('прямую ссылку на запись', text)
        self.assertIn('название канала, чтобы посмотреть список записей', text)
        self.assertNotIn('Premium', text)
        self.assertNotIn('http', text)
        self.app.create_task.assert_not_called()
        videos.fetch_user_by_login.assert_not_awaited()
        self.metadata.assert_not_awaited()

    async def test_all_legacy_input_callbacks_are_rejected_without_state_changes(self):
        self.context.user_data['chat_choice'] = object()
        pending = self.context.user_data['chat_choice']
        for owner in (7, 8):
            for action in ('vod', 'channel', 'cancel', 'unknown'):
                update = self.callback('ui:input:'+'a'*16+':'+action, owner=owner)
                for _ in range(2):
                    await inputs.input_menu_callback(update, self.context)
                    self.assertFalse(update.callback_query.answer.await_args.kwargs.get('show_alert', False))
                    self.assertEqual('⚠️ Кнопка больше неактуальна', update.callback_query.answer.await_args.args[0])
                    self.assertIs(pending, self.context.user_data['chat_choice'])
                    self.assert_no_input_mode()
        self.assertEqual({'chat_choice': pending}, self.context.user_data)
        self.metadata.assert_not_awaited()
        self.app.create_task.assert_not_called()

    async def test_missing_channel_and_api_failure_are_reported_and_route_is_reusable(self):
        for error, status in ((None, 'not_found'), (TwitchAPIError('MOCK_SECRET', status=503), 'api_error')):
            with self.subTest(status=status):
                videos.fetch_user_by_login.side_effect = error
                videos.fetch_user_by_login.return_value = None
                result = await inputs.text_input(self.request('channel'), self.context)
                self.assertEqual(status, result.status)
                self.assertNotIn(inputs._ROUTE, self.context.user_data)
                self.assertNotIn('vod_pending', self.context.user_data)
                self.assertNotIn('MOCK_SECRET', self.messages[-1][1][0])
        videos.fetch_user_by_login.side_effect = None
        videos.fetch_user_by_login.return_value = videos.TwitchUser('123', 'channel', 'Channel')
        self.assertEqual('ready', (await inputs.text_input(self.request('channel'), self.context)).status)

    async def test_parallel_text_messages_do_not_start_two_preparations(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(*args):
            entered.set()
            await release.wait()
            return SimpleNamespace(length_seconds=60)
        self.metadata.side_effect = slow
        first = self.task(inputs.text_input(self.request('123456789'), self.context))
        await asyncio.wait_for(entered.wait(), 1)
        second = self.request('999')
        waiting = self.task(inputs.text_input(second, self.context))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.metadata.assert_awaited_once()
        release.set()
        await first
        await waiting
        self.assertEqual('started', waiting.result())
        self.assertEqual(2,self.metadata.await_count)

    async def test_missing_vod_or_metadata_error_cleans_input_route_for_retry(self):
        for error in (None, TwitchAPIError('MOCK_SECRET', status=503)):
            with self.subTest(error=type(error).__name__):
                self.metadata.side_effect = error
                self.metadata.return_value = None
                update = self.request('123456789')
                result = await inputs.text_input(update, self.context)
                self.assertIn(result, ('missing', 'error'))
                text = self.context.bot.edit_message_text.await_args.kwargs['text']
                self.assertIn('не найден' if error is None else 'Не удалось', text)
                self.assertNotIn('MOCK_SECRET', text)
                self.assertNotIn(inputs._ROUTE, self.context.user_data)
                self.assertNotIn('vod_link_lookup', self.context.user_data)
                self.assertNotIn('vod_pending', self.context.user_data)
        self.metadata.side_effect = None
        self.metadata.return_value = SimpleNamespace(length_seconds=60)
        self.assertEqual('started', await inputs.text_input(self.request('123456789'), self.context))

    async def test_old_route_completion_does_not_clear_new_channel_route(self):
        metadata_entered, metadata_release = asyncio.Event(), asyncio.Event()
        channel_entered, channel_release = asyncio.Event(), asyncio.Event()
        async def slow_metadata(*args):
            metadata_entered.set()
            await metadata_release.wait()
            return SimpleNamespace(length_seconds=60)
        async def slow_channel(*args):
            channel_entered.set()
            await channel_release.wait()
            return videos.TwitchUser('123', 'channel', 'Channel')
        self.metadata.side_effect = slow_metadata
        videos.fetch_user_by_login.side_effect = slow_channel
        old = self.task(inputs.text_input(self.request('123456789'), self.context))
        await asyncio.wait_for(metadata_entered.wait(), 1)
        await commands.cancel_command(self.request(), self.context)
        new = self.task(inputs.text_input(self.request('channel'), self.context))
        await asyncio.wait_for(channel_entered.wait(), 1)
        route = self.context.user_data[inputs._ROUTE]
        metadata_release.set()
        await old
        self.assertIs(route, self.context.user_data[inputs._ROUTE])
        self.assertNotIn('vod_pending', self.context.user_data)
        channel_release.set()
        self.assertEqual('ready', (await new).status)
        self.assertNotIn(inputs._ROUTE, self.context.user_data)

    async def test_parallel_channel_requests_have_independent_owned_lookups(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def slow(*args):entered.set();await release.wait();return videos.TwitchUser('123','channel','Channel')
        videos.fetch_user_by_login.side_effect=slow
        first=self.task(inputs.text_input(self.request('channel'),self.context));await asyncio.wait_for(entered.wait(),1)
        second=self.task(inputs.text_input(self.request('other'),self.context))
        for _ in range(10):
            if videos.fetch_user_by_login.await_count==2:break
            await asyncio.sleep(0)
        self.assertEqual(2,videos.fetch_user_by_login.await_count)
        release.set();a,b=await asyncio.gather(first,second)
        self.assertTrue(self.browser.is_current(a));self.assertTrue(self.browser.is_current(b))

    async def test_help_and_start_during_lookup_do_not_cancel_or_replace_request(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(*args):
            entered.set()
            await release.wait()
            return SimpleNamespace(length_seconds=60)
        self.metadata.side_effect = slow
        first = self.task(inputs.text_input(self.request('123456789'), self.context))
        await asyncio.wait_for(entered.wait(), 1)
        route = self.context.user_data[inputs._ROUTE]
        for command in (commands.start_command, commands.help_command):
            await command(self.request(), self.context)
            self.assertIs(route, self.context.user_data[inputs._ROUTE])
            self.assert_no_input_mode()
        release.set()
        self.assertEqual('started', await first)

    async def test_cancel_during_metadata_suppresses_old_prompt(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(*args):
            entered.set()
            await release.wait()
            return SimpleNamespace(length_seconds=60)
        self.metadata.side_effect = slow
        first = self.task(inputs.text_input(self.request('123456789'), self.context))
        await asyncio.wait_for(entered.wait(), 1)
        await commands.cancel_command(self.request(), self.context)
        release.set()
        await first
        self.assertNotIn('vod_pending', self.context.user_data)
        self.assertNotIn('vod_link_lookup', self.context.user_data)
        self.runner.assert_not_awaited()

    async def test_progress_cancel_still_targets_current_users_operation(self):
        operation = begin_download(self.context)
        try:
            await vod.pending_cancel_callback(self.callback('ui:pending_cancel'), self.context)
            self.assertTrue(is_cancelled(self.context, operation))
            self.assertEqual(operation, self.app.bot_data['vod_global_operation'])
        finally:
            finish_download(self.context, operation)


if __name__ == '__main__':
    unittest.main()
