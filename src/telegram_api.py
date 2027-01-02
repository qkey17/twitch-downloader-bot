"""Optional fixed loopback endpoint; no login/migration or automatic fallback."""
from contextlib import contextmanager
import logging
from urllib.parse import quote

from httpx import AsyncByteStream, SyncByteStream
from telegram.error import TelegramError
from telegram.request import HTTPXRequest

from .config import ConfigurationError
from .workers.worker_io import run_blocking
from .video_timing import mark_body_finished, measure

LOCAL_BASE_URL = 'http://127.0.0.1:8081/bot'
LOCAL_FILE_URL = 'http://127.0.0.1:8081/file/bot'


class _VideoMultipartStream(AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        # HTTPX's multipart stream uses synchronous file reads even with
        # AsyncClient. Wait for each read before the caller can close the file.
        chunks = iter(self.stream)
        while True:
            with measure('multipart_read'):
                chunk = await run_blocking(next, chunks, None)
            if chunk is None:
                break
            yield chunk
        mark_body_finished()

    async def aclose(self):
        await self.stream.aclose()


async def _stream_video_upload(request):
    if (request.url.path.endswith(('/sendVideo', '/sendRichMessage', '/editMessageText'))
            and request.headers.get('content-type', '').startswith('multipart/form-data;')
            and isinstance(request.stream, SyncByteStream)
            and isinstance(request.stream, AsyncByteStream)):
        request.stream = _VideoMultipartStream(request.stream)


class _RedactingFormatter(logging.Formatter):
    def __init__(self, original, token):
        super().__init__()
        self.original = original or logging.Formatter()
        self.secrets = (token, quote(token, safe=''))

    def format(self, record):
        # Redact the final rendering, including exception chains and % arguments.
        text = self.original.format(record)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, '[redacted]')
        return text


@contextmanager
def _local_diagnostics(token):
    # main.setup_logging installs the root handlers before constructing the bot.
    handlers = [(handler, handler.formatter) for handler in logging.getLogger().handlers]
    for handler, formatter in handlers:
        handler.setFormatter(_RedactingFormatter(formatter, token))
    try:
        yield
    except TelegramError:
        raise ConfigurationError(
            'Local Telegram Bot API failed at 127.0.0.1:8081; '
            'check service readiness and bot authorization. No cloud fallback was attempted.'
        ) from None
    finally:
        for handler, formatter in handlers:
            handler.setFormatter(formatter)


def build_application(builder, mode, token):
    if mode == 'cloud':
        return builder.build()
    if mode != 'local':
        raise ConfigurationError('Invalid Telegram API mode')
    with _local_diagnostics(token):
        # Keep token-bearing loopback requests off environment-configured proxies.
        return (
            builder.base_url(LOCAL_BASE_URL).base_file_url(LOCAL_FILE_URL)
            .local_mode(True)
            .request(HTTPXRequest(httpx_kwargs={
                "trust_env": False, "event_hooks": {"request": [_stream_video_upload]},
            }))
            .get_updates_request(HTTPXRequest(connection_pool_size=1, httpx_kwargs={"trust_env": False}))
            .build()
        )


def run_polling(app, mode, token, *, drop_pending_updates):
    from .telegram_private import ALLOWED_UPDATES

    if mode == 'cloud':
        return app.run_polling(drop_pending_updates=drop_pending_updates, allowed_updates=ALLOWED_UPDATES)
    if mode != 'local':
        raise ConfigurationError('Invalid Telegram API mode')
    with _local_diagnostics(token):
        return app.run_polling(drop_pending_updates=False, allowed_updates=ALLOWED_UPDATES)
