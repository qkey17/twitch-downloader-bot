"""Minimal private HTTP/1.1 endpoint behind the existing HTTPS reverse proxy."""
import asyncio
import hmac
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks import collect

PATH = b'/internal/otinel/v1/diagnostics'
MAX_BODY = 16384
MAX_HEADER = 8192
TOKEN = re.compile(rb'[A-Za-z0-9_-]{43}')
STATUS = {200: 'OK', 400: 'Bad Request', 401: 'Unauthorized', 404: 'Not Found',
          405: 'Method Not Allowed', 503: 'Service Unavailable'}


def load_token():
    directory = Path(os.environ['CREDENTIALS_DIRECTORY'])
    with (directory / 'diagnostics-token').open('rb') as source:
        token = source.read(45).removesuffix(b'\n')
    if not TOKEN.fullmatch(token):
        raise ValueError('invalid credential')
    return token


def encode(status, value):
    body = json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    if len(body) > MAX_BODY:
        status, body = 503, b'{"error":"unavailable"}'
    headers = (f'HTTP/1.1 {status} {STATUS[status]}\r\nContent-Type: application/json\r\n'
               f'Cache-Control: no-store\r\nContent-Length: {len(body)}\r\n'
               'Connection: close\r\n')
    if status == 401:
        headers += 'WWW-Authenticate: Bearer\r\n'
    return headers.encode('ascii') + b'\r\n' + body


def parse(raw):
    if len(raw) > MAX_HEADER or not raw.endswith(b'\r\n\r\n'):
        raise ValueError('request size')
    lines = raw[:-4].split(b'\r\n')
    method, target, protocol = lines[0].split(b' ')
    if protocol not in (b'HTTP/1.0', b'HTTP/1.1'):
        raise ValueError('protocol')
    headers = {}
    for line in lines[1:]:
        name, colon, value = line.partition(b':')
        if not colon or not re.fullmatch(rb'[A-Za-z0-9-]+', name):
            raise ValueError('header')
        key = name.lower()
        if key == b'authorization' and key in headers:
            headers[key] = b''
            continue
        if key in headers and key in (b'content-length', b'transfer-encoding'):
            raise ValueError('duplicate sensitive header')
        headers[key] = value.strip(b' \t')
    return method, target, headers


class Endpoint:
    def __init__(self, token, collector=collect):
        if not TOKEN.fullmatch(token):
            raise ValueError('invalid credential')
        self.token, self.collector = b'Bearer ' + token, collector
        self.connections = 0
        self.collecting = False

    async def answer(self, reader):
        try:
            raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 2)
            method, target, headers = parse(raw)
        except (ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return encode(400, {'error': 'invalid_request'})
        if not hmac.compare_digest(headers.get(b'authorization', b''), self.token):
            return encode(401, {'error': 'unauthorized'})
        if method != b'GET':
            return encode(405, {'error': 'method'})
        if target != PATH:
            return encode(404, {'error': 'not_found'})
        if headers.get(b'content-length', b'0') != b'0' or b'transfer-encoding' in headers:
            return encode(400, {'error': 'invalid_request'})
        if self.collecting:
            return encode(503, {'error': 'unavailable'})
        self.collecting = True
        try:
            value = await asyncio.wait_for(self.collector(), 12)
            return encode(200, value)
        except Exception:
            return encode(503, {'error': 'unavailable'})
        finally:
            self.collecting = False

    async def handle(self, reader, writer):
        if self.connections >= 8:
            writer.close()
            return
        self.connections += 1
        try:
            writer.write(await self.answer(reader))
            await asyncio.wait_for(writer.drain(), 2)
        except (OSError, TimeoutError):
            pass
        finally:
            self.connections -= 1
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 1)
            except (OSError, TimeoutError):
                pass


async def main():
    endpoint = Endpoint(load_token())
    server = await asyncio.start_server(endpoint.handle, '127.0.0.1', 18961,
                                        limit=MAX_HEADER, backlog=8)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except (OSError, ValueError, KeyError):
        sys.exit('Diagnostic endpoint configuration or bind failed')
