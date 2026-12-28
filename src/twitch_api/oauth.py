"""Process-wide Twitch Helix app authorization."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
import re
from pathlib import Path
import time

import aiohttp

from src import config
from .oauth_cache import TokenCache

LOG = logging.getLogger(__name__)
TOKEN_URL = 'https://id.twitch.tv/oauth2/token'
VALIDATE_URL = 'https://id.twitch.tv/oauth2/validate'
VALIDATE_INTERVAL = 50 * 60
REFRESH_MARGIN = 10 * 60
TIMEOUT = aiohttp.ClientTimeout(total=10)


class AppAuthorization:
    def __init__(self, credentials, session, notify=None, alert_path=None, clock=time.monotonic, cache=None):
        self.credentials = credentials
        self.session = session
        self.notify = notify
        self.alert_path = alert_path
        self.clock = clock
        self.token = credentials.access_token or None
        self.expires = None
        self.refresh_at = 0
        self.validate_at = 0
        self.retry_at = 0
        self.failures = 0
        self.alerted = bool(alert_path and alert_path.exists())
        self.generation = 0
        self.lock = asyncio.Lock()
        self.operations = set()
        self.cache = cache if credentials.client_secret else None
        if self.cache is not None:
            cached = self.cache.load(credentials.client_id)
            if cached is not None:
                self.token, remaining = cached
                self._set_expiry(remaining, self.clock())

    def usable(self):
        return self.token is not None and (self.expires is None or self.clock() < self.expires)

    def _set_expiry(self, seconds, started):
        self.expires = started + seconds
        self.refresh_at = self.expires - min(REFRESH_MARGIN, seconds / 5)

    def _invalidate(self):
        self.token = None
        if self.cache is not None:
            self.cache.clear()

    def _cache_token(self):
        if self.cache is not None and self.usable() and self.expires is not None:
            self.cache.save(self.credentials.client_id, self.token, self.expires - self.clock())

    def _backoff(self):
        self.failures += 1
        delay = min(900, 30 * 2 ** min(self.failures - 1, 5))
        self.retry_at = self.clock() + delay

    async def _alert(self):
        if self.alerted:
            return
        self.alerted = True
        LOG.error('Twitch Helix authorization unavailable')
        if self.notify is None:
            LOG.warning("Twitch OAuth owner notification is not configured")
            return
        # Reserve the incident before sending. A timeout can mean Telegram accepted it.
        if self.alert_path is not None:
            try:
                with self.alert_path.open('x'):
                    pass
            except FileExistsError:
                return
            except OSError:
                LOG.warning('Twitch OAuth alert marker could not be written')
        try:
            async with asyncio.timeout(10):
                await self.notify()
        except Exception:
            LOG.warning('Twitch OAuth owner notification failed')

    def _recovered(self):
        if not self.alerted:
            return
        self.alerted = False
        if self.alert_path is not None:
            try:
                self.alert_path.unlink(missing_ok=True)
            except OSError:
                LOG.warning('Twitch OAuth alert marker could not be cleared')

    async def _validate(self):
        started = self.clock()
        self.validate_at = started + 60
        try:
            async with self.session.get(VALIDATE_URL, headers={'Authorization': f'OAuth {self.token}'},
                                        timeout=TIMEOUT, allow_redirects=False) as response:
                if response.status == 401:
                    self._invalidate()
                    return
                if response.status != 200:
                    from .client import _parse_retry_after
                    delay = _parse_retry_after(response.headers.get("Retry-After"))
                    if delay is not None:
                        self.validate_at = max(self.validate_at, self.clock() + delay)
                    LOG.warning('Twitch OAuth validation failed (HTTP %s)', response.status)
                    return
                data = await response.json()
                if not isinstance(data, dict):
                    raise ValueError
                seconds = data.get('expires_in')
                if data.get('client_id') != self.credentials.client_id:
                    self._invalidate()
                    return
                if self.credentials.client_secret and (data.get('user_id') or data.get('login')):
                    self._invalidate()
                    return
                if type(seconds) is not int or not 0 <= seconds <= 2**31 - 1:
                    raise ValueError
                self._set_expiry(seconds, started)
                self.validate_at = started + VALIDATE_INTERVAL
                if self.usable():
                    self._cache_token()
                    self._recovered()
                else:
                    self._invalidate()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError):
            LOG.warning('Twitch OAuth validation temporarily unavailable')

    async def _issue(self):
        started = self.clock()
        self._backoff()
        try:
            async with self.session.post(TOKEN_URL, data={
                'client_id': self.credentials.client_id,
                'client_secret': self.credentials.client_secret,
                'grant_type': 'client_credentials',
            }, timeout=TIMEOUT, allow_redirects=False) as response:
                if response.status != 200:
                    from .client import _parse_retry_after
                    delay = _parse_retry_after(response.headers.get("Retry-After"))
                    if delay is not None:
                        self.retry_at = max(self.retry_at, self.clock() + delay)
                    LOG.warning('Twitch OAuth issuance failed (HTTP %s)', response.status)
                    return
                data = await response.json()
                if not isinstance(data, dict):
                    raise ValueError
                token, seconds = data.get('access_token'), data.get('expires_in')
                if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token)
                        or type(seconds) is not int or not 0 < seconds <= 2**31 - 1
                        or seconds <= self.clock() - started
                        or str(data.get('token_type', '')).lower() != 'bearer'):
                    raise ValueError
                self.token = token
                self.generation += 1
                self._set_expiry(seconds, started)
                self.validate_at = started + VALIDATE_INTERVAL
                self.failures = 0
                self.retry_at = 0
                self._cache_token()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError):
            LOG.warning('Twitch OAuth issuance temporarily unavailable')

    async def _maintain(self):
        if self.usable() and self.clock() >= self.validate_at:
            await self._validate()
        if self.credentials.client_secret and self.clock() >= self.retry_at:
            if not self.usable() or self.expires is None or self.clock() >= self.refresh_at:
                await self._issue()
        if not self.usable():
            await self._alert()

    async def headers(self, rejected=None):
        # A caller's cancellation (e.g. an optional clip lookup timeout) must
        # not abort a shared token exchange for other concurrent callers.
        operation = asyncio.create_task(self._headers(rejected))
        self.operations.add(operation)
        operation.add_done_callback(self.operations.discard)
        return await asyncio.shield(operation)

    async def _headers(self, rejected):
        async with self.lock:
            if rejected is not None and self.generation == rejected:
                self._invalidate()
            await self._maintain()
            if not self.usable():
                return None
            return self.generation, {'Client-ID': self.credentials.client_id, 'Authorization': f'Bearer {self.token}'}

    async def finish(self, generation, status):
        async with self.lock:
            if self.generation != generation or not self.usable():
                return
            if status == 401:
                self._invalidate()
                self._backoff()
                await self._alert()
            elif 200 <= status < 300:
                self._recovered()

    async def close(self):
        operations = list(self.operations)
        for task in operations:
            task.cancel()
        await asyncio.gather(*operations, return_exceptions=True)

    async def run(self):
        while True:
            await self.headers()
            await asyncio.sleep(15)


_manager = None


def start(app):
    global _manager
    # main() validates config before polling; isolated lifecycle callers may omit it.
    if not os.getenv(config.ENV_TWITCH_CLIENT_ID):
        return
    credentials = config.get_twitch_credentials()
    owner = config.get_admin_user_id()

    async def notify():
        await app.bot.send_message(owner, 'TCD: авторизация Twitch Helix недоступна. Проверьте настройки приложения Twitch и состояние OAuth. Автоматическое восстановление продолжится при наличии Client Secret.')

    _manager = AppAuthorization(credentials, app.bot_data['aiohttp'], notify if owner else None,
                                Path(str(config.DB_PATH) + '.twitch-oauth-alert'),
                                cache=TokenCache(Path(str(config.DB_PATH) + '.twitch-oauth-cache')))
    app.bot_data['twitch_oauth_task'] = asyncio.create_task(_manager.run())


async def stop(app):
    global _manager
    task = app.bot_data.pop('twitch_oauth_task', None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _manager.close()
        _manager = None


@asynccontextmanager
async def helix_get(session, url, headers_factory, **kwargs):
    """One retry at most, outside the first response context, shared by all Helix callers."""
    manager = _manager
    if manager is None:
        async with session.get(url, headers=headers_factory(), **kwargs) as response:
            yield response
        return
    from .client import TwitchAPIError

    kwargs['allow_redirects'] = False
    authorization = await manager.headers()
    if authorization is None:
        raise TwitchAPIError('Twitch Helix authorization unavailable', status=401)
    generation, headers = authorization
    async with session.get(url, headers=headers, **kwargs) as response:
        if response.status != 401:
            await manager.finish(generation, response.status)
            yield response
            return
    authorization = await manager.headers(rejected=generation)
    if authorization is None:
        raise TwitchAPIError('Twitch Helix authorization unavailable', status=401)
    generation, headers = authorization
    async with session.get(url, headers=headers, **kwargs) as response:
        await manager.finish(generation, response.status)
        yield response
