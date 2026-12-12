import asyncio
import io
import logging
import os
import tempfile
import threading
from pathlib import Path
import traceback
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace
from urllib.parse import quote

import httpx
from telegram import Update

from telegram.error import InvalidToken, NetworkError, TimedOut
from telegram.ext import Application, CommandHandler
from telegram.request import HTTPXRequest
from telegram._utils.files import parse_file_input

from src import config, main, telegram_api, video_fragments
from src.video_timing import profile_part

TOKEN = '123456789:fake-token-for-api-mode-tests'


class ModeTests(unittest.TestCase):
    def test_unset_and_explicit_cloud(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual('cloud', config.get_telegram_api_mode())
            os.environ['TCD_TELEGRAM_API_MODE'] = 'cloud'
            self.assertEqual('cloud', config.get_telegram_api_mode())

    def test_explicit_local(self):
        with patch.dict(os.environ, {'TCD_TELEGRAM_API_MODE': 'local'}, clear=True):
            self.assertEqual('local', config.get_telegram_api_mode())

    def test_pending_updates_are_preserved_locally_and_during_cloud_recovery(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(config.get_telegram_drop_pending_updates('cloud'))
            self.assertFalse(config.get_telegram_drop_pending_updates('local'))
            os.environ['TCD_TELEGRAM_KEEP_PENDING_UPDATES'] = '1'
            self.assertFalse(config.get_telegram_drop_pending_updates('cloud'))
            os.environ['TCD_TELEGRAM_KEEP_PENDING_UPDATES'] = TOKEN
            with self.assertRaisesRegex(config.ConfigurationError, 'TCD_TELEGRAM_KEEP_PENDING_UPDATES') as caught:
                config.get_telegram_drop_pending_updates('cloud')
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_invalid_values_are_not_echoed(self):
        for value in ('', 'LOCAL', ' cloud ', 'auto', 'http://localhost:8081/bot'+TOKEN):
            with self.subTest(value=value), patch.dict(os.environ, {'TCD_TELEGRAM_API_MODE': value}, clear=True):
                with self.assertRaises(config.ConfigurationError) as error:
                    config.get_telegram_api_mode()
                self.assertEqual("TCD_TELEGRAM_API_MODE must be 'cloud' or 'local'", str(error.exception))
                self.assertNotIn(TOKEN, str(error.exception))

    def test_invalid_mode_stops_main_before_application_or_credentials(self):
        with patch.dict(os.environ, {'TCD_TELEGRAM_API_MODE': TOKEN}, clear=True), \
             patch.object(main, 'setup_logging'), patch.object(main, 'get_telegram_bot_token') as token, \
             patch.object(main.Application, 'builder') as builder, self.assertLogs('tcd', 'ERROR') as logs:
            with self.assertRaises(config.ConfigurationError):
                main.main()
        token.assert_not_called(); builder.assert_not_called()
        self.assertNotIn(TOKEN, '\n'.join(logs.output))


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def build(self, mode):
        with patch.object(HTTPXRequest, 'do_request', new=AsyncMock(side_effect=AssertionError('No network'))) as network:
            app = telegram_api.build_application(Application.builder().token(TOKEN), mode, TOKEN)
        network.assert_not_awaited()
        for request in app.bot._request:
            self.addAsyncCleanup(request.shutdown)
        return app

    async def test_cloud_retains_real_ptb_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            app = await self.build(config.get_telegram_api_mode())
        self.assertEqual('https://api.telegram.org/bot'+TOKEN, app.bot.base_url)
        self.assertEqual('https://api.telegram.org/file/bot'+TOKEN, app.bot.base_file_url)
        self.assertFalse(app.bot.local_mode)

    async def test_explicit_cloud_matches_default_client(self):
        app = await self.build('cloud')
        self.assertFalse(app.bot.local_mode)
        self.assertEqual('https://api.telegram.org/bot'+TOKEN, app.bot.base_url)

    async def test_local_urls_append_token_once(self):
        app = await self.build('local')
        self.assertTrue(app.bot.local_mode)
        self.assertEqual('http://127.0.0.1:8081/bot'+TOKEN, app.bot.base_url)
        self.assertEqual('http://127.0.0.1:8081/file/bot'+TOKEN, app.bot.base_file_url)
        self.assertEqual(1, app.bot.base_url.count(TOKEN))
        self.assertEqual(1, app.bot.base_file_url.count(TOKEN))

    async def test_local_requests_ignore_environment_proxies(self):
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:9999', 'NO_PROXY': ''}):
            app = await self.build('local')
        for request in app.bot._request:
            self.assertFalse(request._client.trust_env)

    async def test_http_clients_and_timeouts_unchanged_in_both_modes(self):
        for mode in ('cloud', 'local'):
            app = await self.build(mode)
            self.assertIs(app.updater.bot, app.bot)
            self.assertEqual(2, len(app.bot._request))  # PTB's existing polling/API clients.
            for request in app.bot._request:
                self.assertIsInstance(request, HTTPXRequest)
                timeout = request._client.timeout
                self.assertEqual((5,5,5,1), (timeout.connect,timeout.read,timeout.write,timeout.pool))
                self.assertEqual(20, request._media_write_timeout)

    async def test_other_account_gets_about_during_video_upload_and_ack_wait(self):
        started, release_read = threading.Event(), threading.Event()
        body_received, release_response = asyncio.Event(), asyncio.Event()
        responses = asyncio.Queue()
        payload = b'fixture-video-data' * 8192
        owner_chat = {'id': 7, 'type': 'private'}
        other_chat = {'id': 8, 'type': 'private'}
        other_user = {'id': 8, 'first_name': 'Viewer', 'is_bot': False}

        class SlowVideo(io.BufferedReader):
            def read(self, size=-1):
                if not started.is_set():
                    started.set()
                    if not release_read.wait(3):
                        raise OSError('Video read prevented the bot from processing /about')
                return super().read(size)

        async def bot_api(request):
            method = request.url.path.rsplit('/', 1)[-1]
            if method == 'getMe':
                result = {'id': 123456789, 'is_bot': True, 'first_name': 'TCD', 'username': 'tcd_bot'}
            elif method == 'sendVideo':
                body = await request.aread()
                self.assertEqual(len(body), int(request.headers['content-length']))
                self.assertTrue(request.headers['content-type'].startswith('multipart/form-data;'))
                self.assertIn(payload, body)
                body_received.set()
                await release_response.wait()
                result = {'message_id': 11, 'date': 1, 'chat': owner_chat,
                          'video': {'file_id': 'sent', 'file_unique_id': 'sent-unique', 'width': 640,
                                    'height': 360, 'duration': 4, 'file_size': len(payload)}}
            elif method == 'sendMessage':
                await responses.put(request)
                result = {'message_id': 12, 'date': 1, 'chat': other_chat}
            else:
                self.fail(f'Unexpected Bot API method: {method}')
            return httpx.Response(200, json={'ok': True, 'result': result})

        make_request = HTTPXRequest

        def local_transport(*args, **kwargs):
            kwargs['httpx_kwargs']['transport'] = httpx.MockTransport(bot_api)
            return make_request(*args, **kwargs)

        with patch.object(telegram_api, 'HTTPXRequest', side_effect=local_transport):
            app = telegram_api.build_application(Application.builder().token(TOKEN), 'local', TOKEN)
        app.add_handler(CommandHandler('help', main.help_command))
        self.assertEqual(1, app.update_processor.max_concurrent_updates)
        await app.initialize()
        await app.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root/'part.mp4'
                output.write_bytes(payload)
                original_open = Path.open

                def open_file(path, *args, **kwargs):
                    if path == output and args == ('rb',):
                        return SlowVideo(original_open(path, 'rb', buffering=0))
                    return original_open(path, *args, **kwargs)

                async def help_request(update_id):
                    update = Update.de_json({'update_id': update_id, 'message': {
                        'message_id': update_id, 'date': 1, 'from': other_user, 'chat': other_chat,
                        'text': '/help', 'entities': [{'type': 'bot_command', 'offset': 0, 'length': 5}],
                    }}, app.bot)
                    await app.update_queue.put(update)
                    response = await asyncio.wait_for(responses.get(), 2)
                    self.assertIn(b'chat_id=8', await response.aread())

                manager = video_fragments.VideoJobs(app, root)
                operation = {'version': 1, 'owner': 7, 'chat': 7, 'id': 'a'*32, 'total': 2, 'cursor': 0,
                             'confirmed': [], 'settle_free': None}
                part = SimpleNamespace(start=0, end=4, size=len(payload), digest='fixture',
                                       next_cursor=1, width=640, height=360)
                app.bot_data[video_fragments.KEY] = manager
                preparation_started = asyncio.Event()
                stop_preparation = asyncio.Event()

                async def prepare():
                    preparation_started.set()
                    await stop_preparation.wait()

                def overlap(_):
                    manager.prefetch = asyncio.create_task(prepare())

                with (patch.object(Path, 'open', open_file),
                      patch('src.config.get_admin_user_id', return_value=7), profile_part(1) as stats):
                    manager.task = asyncio.create_task(
                        manager.deliver(operation, part, output, AsyncMock(), None, None, Mock(free=[0]), overlap))
                    try:
                        self.assertTrue(await asyncio.to_thread(started.wait, 2))
                        await asyncio.wait_for(preparation_started.wait(), 2)
                        await help_request(21)
                        self.assertFalse(manager.prefetch.done())
                        self.assertFalse(release_read.is_set())
                        self.assertTrue(manager.active)
                        pending = manager.state.read()
                        self.assertEqual(0, pending['cursor'])
                        self.assertEqual(len(payload), pending['sending']['size'])
                        release_read.set()
                        await asyncio.wait_for(body_received.wait(), 2)
                        await help_request(22)
                        self.assertTrue(manager.active)
                        self.assertEqual([], operation['confirmed'])
                    finally:
                        release_read.set()
                        release_response.set()
                        stop_preparation.set()
                        if manager.prefetch:
                            await manager.prefetch
                        await asyncio.wait_for(manager.task, 5)
                self.assertGreater(stats['loopback_body_ms'], 0)
                self.assertGreater(stats['wait_local_api_ms'], 0)
                self.assertIn('multipart_read_ms', stats)
                self.assertEqual(1, operation['cursor'])
                self.assertEqual(11, operation['confirmed'][0]['message_id'])
        finally:
            await app.stop()
            await app.shutdown()

    async def test_local_mode_supports_path_uri_without_reading_file(self):
        app = await self.build('local')
        path = Path('future-result.html').absolute()
        with patch('telegram._utils.files.is_local_file', return_value=True), \
             patch.object(Path, 'open', side_effect=AssertionError('Must not read file')):
            self.assertEqual(path.as_uri(), parse_file_input(path, local_mode=app.bot.local_mode))


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.formatter = logging.Formatter('%(levelname)s %(message)s')
        self.handler.setFormatter(self.formatter)
        logging.getLogger().addHandler(self.handler)
        self.addCleanup(logging.getLogger().removeHandler, self.handler)

    def test_one_poller_and_correct_pending_update_policy(self):
        for mode, keep_pending, drop_pending in (('cloud', '0', True), ('cloud', '1', False), ('local', '0', False)):
            env = {'TCD_TELEGRAM_API_MODE': mode, 'TCD_TELEGRAM_KEEP_PENDING_UPDATES': keep_pending}
            with self.subTest(mode=mode, keep_pending=keep_pending), patch.dict(os.environ, env, clear=True), \
                 patch.object(main, 'get_telegram_bot_token', return_value=TOKEN), \
                 patch.object(main, 'validate_credentials'), patch.object(main, 'setup_logging'), \
                 patch.object(main.Application, 'builder') as factory:
                builder = factory.return_value
                for method in (
                    'application_class', 'token', 'post_init', 'post_stop', 'post_shutdown',
                    'base_url', 'base_file_url', 'local_mode', 'request', 'get_updates_request',
                ):
                    getattr(builder, method).return_value = builder
                app = builder.build.return_value
                main.main()
                factory.assert_called_once_with(); builder.build.assert_called_once_with()
                app.run_polling.assert_called_once_with(drop_pending_updates=drop_pending,
                                                        allowed_updates=main.telegram_private.ALLOWED_UPDATES)
                builder.application_class.assert_called_once_with(main.TcdApplication)
                builder.post_init.assert_called_once_with(main.post_init)
                builder.post_stop.assert_called_once_with(main.post_stop)
                builder.post_shutdown.assert_called_once_with(main.post_shutdown)
                app.add_handler.assert_called()
                if mode == 'cloud':
                    builder.base_url.assert_not_called(); builder.base_file_url.assert_not_called()
                    builder.local_mode.assert_not_called()
                else:
                    builder.base_url.assert_called_once_with(telegram_api.LOCAL_BASE_URL)
                    builder.base_file_url.assert_called_once_with(telegram_api.LOCAL_FILE_URL)
                    builder.local_mode.assert_called_once_with(True)

    def test_local_failure_is_sanitized_and_never_retries_cloud(self):
        for error_type in (NetworkError, TimedOut, InvalidToken):
            app = Mock()
            url = telegram_api.LOCAL_BASE_URL + TOKEN
            def fail(**kwargs):
                try:
                    raise error_type(url)
                except error_type:
                    logging.getLogger('telegram.ext').error('Startup at %s', url, exc_info=True)
                    raise
            app.run_polling.side_effect = fail
            with self.subTest(error=error_type):
                with self.assertRaises(config.ConfigurationError) as caught:
                    telegram_api.run_polling(app, 'local', TOKEN, drop_pending_updates=False)
                diagnostic = ''.join(traceback.format_exception(caught.exception))
                self.assertNotIn(TOKEN, diagnostic)
                self.assertIn('No cloud fallback', diagnostic)
                app.run_polling.assert_called_once_with(drop_pending_updates=False,
                                                        allowed_updates=main.telegram_private.ALLOWED_UPDATES)
                self.assertIs(self.handler.formatter, self.formatter)
        self.assertNotIn(TOKEN, self.stream.getvalue())
        self.assertIn('[redacted]', self.stream.getvalue())

    def test_local_build_debug_logs_and_invalid_token_are_sanitized(self):
        logger = logging.getLogger('telegram')
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.setLevel, old_level)
        builder = Mock()
        builder.base_url.return_value = builder
        builder.base_file_url.return_value = builder
        builder.local_mode.return_value = builder
        builder.request.return_value = builder
        builder.get_updates_request.return_value = builder
        def fail():
            logger.debug('URL %s or encoded %s', TOKEN, quote(TOKEN, safe=''))
            raise InvalidToken(TOKEN)
        builder.build.side_effect = fail
        with self.assertRaises(config.ConfigurationError) as caught:
            telegram_api.build_application(builder, 'local', TOKEN)
        self.assertNotIn(TOKEN, ''.join(traceback.format_exception(caught.exception)))
        self.assertNotIn(TOKEN, self.stream.getvalue())
        self.assertNotIn(quote(TOKEN, safe=''), self.stream.getvalue())
        self.assertIs(self.handler.formatter, self.formatter)

    def test_cloud_does_not_intercept_errors_or_change_formatters(self):
        app = Mock()
        error = NetworkError('cloud unavailable')
        app.run_polling.side_effect = error
        with self.assertRaises(NetworkError) as caught:
            telegram_api.run_polling(app, 'cloud', TOKEN, drop_pending_updates=True)
        self.assertIs(error, caught.exception)
        self.assertIs(self.handler.formatter, self.formatter)
        app.run_polling.assert_called_once_with(drop_pending_updates=True,
                                                        allowed_updates=main.telegram_private.ALLOWED_UPDATES)

    def test_real_ptb_local_bootstrap_failure_does_not_poll_or_fallback(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        apps = []
        original_build = telegram_api.build_application
        def capture(*args):
            app = original_build(*args)
            apps.append(app)
            return app
        request = AsyncMock(side_effect=NetworkError('Unreachable '+TOKEN))
        logger = logging.getLogger('telegram')
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with patch.dict(os.environ, {'TCD_TELEGRAM_API_MODE':'local'}, clear=True), \
                 patch.object(main, 'get_telegram_bot_token', return_value=TOKEN), \
                 patch.object(main, 'validate_credentials'), patch.object(main, 'setup_logging'), \
                 patch.object(main, 'post_init', new=AsyncMock()) as initialized, \
                 patch.object(main, 'post_shutdown', new=AsyncMock()), \
                 patch.object(main, 'build_application', side_effect=capture), \
                 patch.object(HTTPXRequest, 'do_request', new=request):
                with self.assertRaises(config.ConfigurationError) as caught:
                    main.main()
            self.assertEqual(1, len(apps))
            request.assert_awaited_once()
            self.assertEqual(telegram_api.LOCAL_BASE_URL+TOKEN+'/getMe', request.call_args.kwargs['url'])
            self.assertFalse(apps[0].updater.running)
            initialized.assert_not_awaited()
            self.assertNotIn(TOKEN, ''.join(traceback.format_exception(caught.exception)))
            self.assertNotIn(TOKEN, self.stream.getvalue())
        finally:
            logger.setLevel(old_level)
            if not loop.is_closed(): loop.close()
            async def cleanup():
                for app in apps:
                    for client in app.bot._request:
                        await client.shutdown()
            asyncio.run(cleanup())
            asyncio.set_event_loop(None)

    def test_unvalidated_mode_cannot_silently_enable_local(self):
        builder, app = Mock(), Mock()
        with self.assertRaises(config.ConfigurationError):
            telegram_api.build_application(builder, 'auto', TOKEN)
        with self.assertRaises(config.ConfigurationError):
            telegram_api.run_polling(app, 'auto', TOKEN, drop_pending_updates=False)
        builder.build.assert_not_called(); builder.base_url.assert_not_called()
        app.run_polling.assert_not_called()
