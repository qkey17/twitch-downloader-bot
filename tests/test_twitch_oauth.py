import asyncio
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from src.config import ConfigurationError, TwitchCredentials, get_twitch_credentials
from src.twitch_api import oauth
from src.twitch_api.client import TwitchAPIError
from src.twitch_api.oauth_cache import TokenCache


class Response:
    def __init__(self, status=200, data=None, headers=None):
        self.status = status
        self.data = data
        self.headers = headers or {}

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


def issued(token='new-token', seconds=3600):
    return Response(data={'access_token': token, 'expires_in': seconds, 'token_type': 'bearer'})


def valid(seconds=3600):
    return Response(data={'client_id': 'client', 'expires_in': seconds, 'login': None, 'user_id': None})


class Session:
    def __init__(self):
        self.posts = []
        self.gets = []
        self.issue = [issued()]
        self.validate = [valid()]
        self.helix = lambda headers: Response()

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        outcome = self.issue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        if url == oauth.VALIDATE_URL:
            outcome = self.validate.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return self.helix(kwargs['headers'])


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1000
        self.session = Session()
        self.notify = AsyncMock()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.marker = Path(self.directory.name) / 'alert'

    def manager(self, seed='', secret='secret'):
        return oauth.AppAuthorization(TwitchCredentials('client', seed, secret), self.session,
                                      self.notify, self.marker, clock=lambda: self.now)

    async def test_parallel_first_use_and_exchange_contract(self):
        manager = self.manager()
        results = await asyncio.gather(*(manager.headers() for _ in range(40)))
        self.assertEqual(len(self.session.posts), 1)
        self.assertEqual(results, [results[0]] * 40)
        url, kwargs = self.session.posts[0]
        self.assertEqual(url, oauth.TOKEN_URL)
        self.assertEqual(kwargs['data']['grant_type'], 'client_credentials')
        self.assertEqual(kwargs['data']['client_secret'], 'secret')
        self.assertFalse(kwargs['allow_redirects'])
        self.notify.assert_not_awaited()

    async def test_concurrent_401_one_exchange_and_one_retry_per_request(self):
        manager = self.manager('old')
        self.session.helix = lambda headers: Response(401 if headers['Authorization'] == 'Bearer old' else 200)
        await manager.headers()

        async def request():
            async with oauth.helix_get(self.session, 'https://api.twitch.tv/helix/users', lambda: {}) as result:
                return result.status

        with patch.object(oauth, '_manager', manager):
            self.assertEqual(await asyncio.gather(*(request() for _ in range(30))), [200] * 30)
        self.assertEqual(len(self.session.posts), 1)
        self.assertLessEqual(len(self.session.gets), 61)
        self.notify.assert_not_awaited()

    async def test_repeated_401_cooldown_and_persistent_dedup(self):
        manager = self.manager('old')
        self.session.helix = lambda headers: Response(401)
        with patch.object(oauth, '_manager', manager):
            async with oauth.helix_get(self.session, 'https://api.twitch.tv/helix/users', lambda: {}) as response:
                self.assertEqual(response.status, 401)
            for _ in range(10):
                with self.assertRaises(TwitchAPIError):
                    async with oauth.helix_get(self.session, 'https://api.twitch.tv/helix/users', lambda: {}):
                        self.fail('no authorized response')
        self.assertEqual(len(self.session.posts), 1)
        self.notify.assert_awaited_once()
        self.assertTrue(self.marker.exists())
        self.session.issue = [Response(503), issued('recovered')]
        restarted = self.manager()
        self.assertIsNone(await restarted.headers())
        self.notify.assert_awaited_once()
        self.now += 31
        generation, _ = await restarted.headers()
        await restarted.finish(generation, 200)
        self.assertFalse(self.marker.exists())

    async def test_proactive_failure_preserves_valid_token_until_expiry(self):
        self.session.issue = [aiohttp.ClientConnectionError('secret must not be logged'), Response(429, headers={'Retry-After': '200'}), issued('fresh')]
        self.session.validate = [valid(100)]
        manager = self.manager('old')
        await manager.headers()
        self.now += 81
        with self.assertLogs(oauth.LOG, level='WARNING') as logs:
            results = await asyncio.gather(*(manager.headers() for _ in range(20)))
        self.assertNotIn('secret must not be logged', str(logs.output))
        self.assertTrue(all(headers['Authorization'] == 'Bearer old' for _, headers in results))
        self.assertEqual(len(self.session.posts), 1)
        self.notify.assert_not_awaited()
        self.now += 31
        self.assertIsNone(await manager.headers())
        self.notify.assert_awaited_once()
        self.now += 199
        self.assertIsNone(await manager.headers())
        self.now += 1
        _, headers = await manager.headers()
        self.assertEqual(headers['Authorization'], 'Bearer fresh')
        self.assertEqual(len(self.session.posts), 3)

    async def test_periodic_validation_revocation_and_legacy_mode(self):
        self.session.validate = [valid(7200), Response(401)]
        manager = self.manager('old', '')
        self.assertIsNotNone(await manager.headers())
        self.now += oauth.VALIDATE_INTERVAL - 1
        self.assertIsNotNone(await manager.headers())
        self.assertEqual(len(self.session.gets), 1)
        self.now += 1
        self.assertIsNone(await manager.headers())
        self.assertEqual(len(self.session.posts), 0)
        self.notify.assert_awaited_once()

    async def test_seed_validation_outage_and_retry(self):
        self.session.validate = [TimeoutError(), valid()]
        self.session.issue = [Response(503)]
        manager = self.manager('old')
        _, headers = await manager.headers()
        self.assertEqual(headers['Authorization'], 'Bearer old')
        self.now += 60
        _, headers = await manager.headers()
        self.assertEqual(headers['Authorization'], 'Bearer old')
        self.notify.assert_not_awaited()

    async def test_cancellation_does_not_cancel_exchange(self):
        manager = self.manager()
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowResponse(Response):
            async def json(self):
                started.set()
                await release.wait()
                return await super().json()

        self.session.issue = [SlowResponse(data=issued().data)]
        caller = asyncio.create_task(manager.headers())
        await started.wait()
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        release.set()
        self.assertIsNotNone(await manager.headers())
        self.assertEqual(len(self.session.posts), 1)
        await manager.close()

    async def test_wrong_client_validation_and_invalid_response(self):
        self.session.validate = [Response(data={'client_id': 'wrong', 'expires_in': 500})]
        self.session.issue = [Response(data={'access_token': 'bad token', 'expires_in': 60, 'token_type': 'bearer'})]
        manager = self.manager('old')
        self.assertIsNone(await manager.headers())
        self.notify.assert_awaited_once()

    async def test_cached_restart_when_twitch_is_unavailable(self):
        cache = SimpleNamespace(load=lambda client: ('cached-token', 3600), save=lambda *args: None,
                                clear=lambda: None)
        manager = oauth.AppAuthorization(TwitchCredentials('client', '', 'secret'), self.session,
                                         self.notify, clock=lambda: self.now, cache=cache)
        self.session.validate = [TimeoutError()]
        _, headers = await manager.headers()
        self.assertEqual(headers['Authorization'], 'Bearer cached-token')
        self.assertEqual(len(self.session.posts), 0)
        self.notify.assert_not_awaited()

    async def test_background_lifecycle_and_restart(self):
        app = SimpleNamespace(bot_data={'aiohttp': self.session}, bot=SimpleNamespace(send_message=AsyncMock()))
        with patch.dict(os.environ, {'TWITCH_CLIENT_ID': 'client', 'TWITCH_CLIENT_SECRET': 'secret'}, clear=True), \
                patch('src.config.DB_PATH', str(Path(self.directory.name) / 'test.db')):
            oauth.start(app)
            task = app.bot_data['twitch_oauth_task']
            try:
                manager = oauth._manager
                self.assertIsNotNone(await manager.headers())
            finally:
                await oauth.stop(app)
            self.assertTrue(task.done())
            self.assertIsNone(oauth._manager)
            self.session.issue = [issued('restart-token')]
            self.session.validate = [valid()]
            oauth.start(app)
            try:
                self.assertIsNotNone(await oauth._manager.headers())
            finally:
                await oauth.stop(app)
        self.assertIsNone(oauth._manager)

    @unittest.skipUnless(os.name == 'posix', 'private POSIX cache permissions')
    async def test_private_cache_restart_and_invalidation(self):
        directory = Path(self.directory.name) / 'cache'
        cache = TokenCache(directory, wall_clock=lambda: self.now)
        credentials = TwitchCredentials('client', '', 'secret')
        manager = oauth.AppAuthorization(credentials, self.session, self.notify,
                                         clock=lambda: self.now, cache=cache)
        await manager.headers()
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(cache.path.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(cache.load('other-client'))
        self.assertNotIn('secret', cache.path.read_text())
        self.now += 10
        self.session.validate = [TimeoutError()]
        restarted = oauth.AppAuthorization(credentials, self.session, self.notify,
                                           clock=lambda: self.now, cache=cache)
        generation, headers = await restarted.headers()
        self.assertEqual(headers['Authorization'], 'Bearer new-token')
        self.assertEqual(len(self.session.posts), 1)
        self.session.issue = [Response(503)]
        self.assertIsNone(await restarted.headers(rejected=generation))
        self.assertFalse(cache.path.exists())
        self.notify.assert_awaited_once()
        cache.save('client', 'test-token', 10)
        cache.path.chmod(0o644)
        self.assertIsNone(cache.load('client'))
        cache.path.chmod(0o600)
        self.now += 11
        self.assertIsNone(cache.load('client'))
        cache.path.unlink()
        outside = Path(self.directory.name) / 'outside'
        outside.write_text('unrelated')
        cache.path.symlink_to(outside)
        self.assertIsNone(cache.load('client'))
        self.assertEqual(outside.read_text(), 'unrelated')

    def test_credentials_compatibility_and_repr(self):
        with patch.dict(os.environ, {'TWITCH_CLIENT_ID': 'client', 'TWITCH_CLIENT_SECRET': 'fake-secret'}, clear=True):
            credentials = get_twitch_credentials()
            self.assertEqual(credentials.access_token, '')
            self.assertNotIn('fake-secret', repr(credentials))
        with patch.dict(os.environ, {'TWITCH_CLIENT_ID': 'client', 'TWITCH_ACCESS_TOKEN': 'legacy-token'}, clear=True):
            self.assertEqual(get_twitch_credentials().access_token, 'legacy-token')
            self.assertNotIn('legacy-token', repr(get_twitch_credentials()))
        with patch.dict(os.environ, {'TWITCH_CLIENT_ID': 'client'}, clear=True):
            with self.assertRaises(ConfigurationError):
                get_twitch_credentials()
