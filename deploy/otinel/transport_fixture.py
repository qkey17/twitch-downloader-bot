"""Temporary synthetic-only transport observer. No diagnostic imports or credentials."""
import asyncio
import hmac
import json

TOKEN = b'Bearer otinel-synthetic-transport-v1'
PREFIX = b'/internal/otinel-test/v1/'
HOST = 'seventelegram.duckdns.org'
SECOND = 'daremote.duckdns.org'
ROUTES = {
    b'same': 'https://' + HOST + PREFIX.decode() + 'same-target',
    b'cross': 'https://' + SECOND + PREFIX.decode() + 'cross-target',
    b'downgrade': 'http://' + HOST + PREFIX.decode() + 'http-target',
}
TARGETS = {b'auth', b'same-target', b'cross-target', b'http-target', b'invalid-tls-target'}
MAX_HEADER = 4096
connections = 0


async def handle(reader, writer):
    global connections
    if connections >= 4:
        writer.close()
        return
    connections += 1
    try:
        raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 2)
        if len(raw) > MAX_HEADER:
            raise ValueError('size')
        lines = raw[:-4].split(b'\r\n')
        method, path, _ = lines[0].split(b' ')
        route = path.removeprefix(PREFIX)
        if method != b'GET' or not path.startswith(PREFIX) or route not in TARGETS | ROUTES.keys():
            raise ValueError('route')
        auth = [line.partition(b':')[2].strip() for line in lines[1:]
                if line.partition(b':')[0].lower() == b'authorization']
        match = len(auth) == 1 and hmac.compare_digest(auth[0], TOKEN)
        # Only fixed route labels and booleans; no raw request or header values.
        print(json.dumps({'route': route.decode('ascii'), 'received': True,
                          'authorization_present': bool(auth), 'authorization_matches': match}), flush=True)
        location = ROUTES.get(route)
        if location is not None:
            status, body = '302 Found', b'{"synthetic":true}'
            extra = 'Location: ' + location + '\r\n'
        elif route == b'auth' and not match:
            status, body, extra = '401 Unauthorized', b'{"synthetic":true}', ''
        else:
            status, body, extra = '200 OK', b'{"synthetic":true}', ''
        response = (f'HTTP/1.1 {status}\r\nContent-Type: application/json\r\nCache-Control: no-store\r\n'
                    f'Content-Length: {len(body)}\r\nConnection: close\r\n{extra}\r\n').encode('ascii')
        writer.write(response + body)
        await asyncio.wait_for(writer.drain(), 2)
    except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        connections -= 1
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 1)
        except (OSError, TimeoutError):
            pass


async def main():
    server = await asyncio.start_server(handle, '127.0.0.1', 18962, limit=MAX_HEADER, backlog=4)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main())
