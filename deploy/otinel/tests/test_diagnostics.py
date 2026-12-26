import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks
import diagnostics
import transport_fixture

TOKEN = b'A' * 43  # deliberately synthetic


def reader(raw):
    stream = asyncio.StreamReader(limit=diagnostics.MAX_HEADER)
    stream.feed_data(raw)
    stream.feed_eof()
    return stream


def request(auth=None, method=b'GET', target=diagnostics.PATH, extra=b''):
    return (method + b' ' + target + b' HTTP/1.1\r\nHost: localhost\r\n'
            + (b'Authorization: ' + auth + b'\r\n' if auth is not None else b'')
            + extra + b'\r\n')


def unpack(raw):
    header, body = raw.split(b'\r\n\r\n', 1)
    return int(header.split(b' ')[1]), header, json.loads(body)


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorization_before_collection(self):
        collect = AsyncMock(return_value={'synthetic': True})
        endpoint = diagnostics.Endpoint(TOKEN, collect)
        for auth in (None, b'Bearer wrong', b'Basic ' + TOKEN):
            status, header, payload = unpack(await endpoint.answer(reader(request(auth))))
            self.assertEqual((status, payload), (401, {'error': 'unauthorized'}))
            self.assertIn(b'Cache-Control: no-store', header)
            self.assertNotIn(TOKEN, header)
        duplicate = request(b'Bearer ' + TOKEN, extra=b'Authorization: Bearer ' + TOKEN + b'\r\n')
        self.assertEqual(unpack(await endpoint.answer(reader(duplicate)))[0], 401)
        collect.assert_not_called()
        status, _, payload = unpack(await endpoint.answer(reader(request(b'Bearer ' + TOKEN))))
        self.assertEqual((status, payload), (200, {'synthetic': True}))
        collect.assert_awaited_once()

    async def test_wrong_method_path_body_and_size(self):
        collect = AsyncMock()
        endpoint = diagnostics.Endpoint(TOKEN, collect)
        for raw, want in (
            (request(b'Bearer ' + TOKEN, method=b'POST'), 405),
            (request(b'Bearer ' + TOKEN, target=diagnostics.PATH + b'?x=1'), 404),
            (request(b'Bearer ' + TOKEN, extra=b'Content-Length: 1\r\n'), 400),
            (request(b'Bearer ' + TOKEN, extra=b'Transfer-Encoding: chunked\r\n'), 400),
            (request(b'Bearer ' + TOKEN, extra=b'A: ' + b'x'*8192 + b'\r\n'), 400),
        ):
            self.assertEqual(unpack(await endpoint.answer(reader(raw)))[0], want)
        collect.assert_not_called()

    async def test_concurrent_collection_and_recovery(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def collect():
            entered.set()
            await release.wait()
            return {}
        endpoint = diagnostics.Endpoint(TOKEN, collect)
        one = asyncio.create_task(endpoint.answer(reader(request(b'Bearer ' + TOKEN))))
        await entered.wait()
        self.assertEqual(unpack(await endpoint.answer(reader(request())))[0], 401)
        self.assertEqual(unpack(await endpoint.answer(reader(request(b'Bearer ' + TOKEN))))[0], 503)
        release.set()
        self.assertEqual(unpack(await one)[0], 200)
        self.assertEqual(unpack(await endpoint.answer(reader(request(b'Bearer ' + TOKEN))))[0], 200)

    async def test_failure_and_body_limit(self):
        endpoint = diagnostics.Endpoint(TOKEN, AsyncMock(side_effect=ValueError('SECRET EXCEPTION')))
        raw = await endpoint.answer(reader(request(b'Bearer ' + TOKEN)))
        self.assertEqual(unpack(raw)[0], 503)
        self.assertNotIn(b'SECRET', raw)
        endpoint.collector = AsyncMock(return_value={'big': 'x'*16384})
        raw = await endpoint.answer(reader(request(b'Bearer ' + TOKEN)))
        status, header, payload = unpack(raw)
        self.assertEqual((status, payload), (503, {'error': 'unavailable'}))
        self.assertIn(b'Content-Type: application/json', header)
        self.assertNotIn(b'Location:', header)

    async def test_configuration_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': tmp}):
                p = Path(tmp)/'diagnostics-token'
                with self.assertRaises(OSError):
                    diagnostics.load_token()
                p.write_bytes(b'short')
                with self.assertRaises(ValueError):
                    diagnostics.load_token()
                p.write_bytes(TOKEN + b'\n')
                self.assertEqual(diagnostics.load_token(), TOKEN)

    async def test_collection_timeout_releases_budget(self):
        endpoint = diagnostics.Endpoint(TOKEN, AsyncMock(side_effect=TimeoutError))
        self.assertEqual(unpack(await endpoint.answer(reader(request(b'Bearer ' + TOKEN))))[0], 503)
        self.assertFalse(endpoint.collecting)
        endpoint.collector = AsyncMock(return_value={})
        self.assertEqual(unpack(await endpoint.answer(reader(request(b'Bearer ' + TOKEN))))[0], 200)


class ChecksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.before = {'LoadState':'loaded', 'ActiveState':'active', 'SubState':'running',
                       'MainPID':'123', 'InvocationID':'a'*32}
        self.status = {'version':1, 'status':'running', 'pid':123, 'token':None,
                       'committed':False, 'running':True}

    async def test_contract_and_isolated_failure(self):
        probes = {
            'oracle': AsyncMock(return_value=checks.result('not_applicable','ready')),
            'tcd': AsyncMock(side_effect=ValueError('private')),
            '7tg': AsyncMock(return_value=checks.result('running','unknown','not_checked')),
            'editor': AsyncMock(side_effect=TimeoutError),
        }
        value = await checks.collect(probes)
        self.assertEqual(value['version'], 1)
        self.assertEqual(set(value['services']), set(probes))
        self.assertEqual(value['services']['oracle']['readiness'], 'ready')
        self.assertEqual(value['services']['tcd']['reason'], 'check_failed')
        self.assertEqual(value['services']['7tg']['readiness'], 'unknown')
        self.assertEqual(value['services']['editor']['reason'], 'readiness_timeout')
        for measure in value['services'].values():
            self.assertLessEqual(measure['observed_at'], value['generated_at'])
            self.assertGreaterEqual(measure['observed_at'], int(time.time()) - 2)
        self.assertNotIn('private', json.dumps(value))

    async def test_collect_parallel(self):
        entered = set()
        async def probe(key):
            entered.add(key)
            for _ in range(10):
                if len(entered) == 4:
                    return checks.result('unknown', 'unknown')
                await asyncio.sleep(.01)
            raise AssertionError('not parallel')
        value = await checks.collect({key: lambda key=key: probe(key) for key in ('oracle','tcd','7tg','editor')})
        self.assertTrue(all('reason' not in x for x in value['services'].values()))

    async def test_oracle_necessary_functions(self):
        with patch.object(checks, 'command', AsyncMock(side_effect=[b'1\n', b'255.4\n'])):
            self.assertEqual(await checks.oracle(), checks.result('not_applicable','ready'))
        with patch.object(checks, 'command', AsyncMock(return_value=b'0\n')):
            self.assertEqual((await checks.oracle())['readiness'], 'not_ready')
        with patch.object(checks, 'command', AsyncMock(side_effect=[b'1', OSError()])):
            self.assertEqual((await checks.oracle())['readiness'], 'unknown')

    async def test_real_subprocess_deadline_and_output_limit(self):
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            await checks.command((sys.executable, '-c', 'import time; time.sleep(10)'), .2)
        self.assertLess(time.monotonic() - start, 2)
        with self.assertRaises(ValueError):
            await checks.command((sys.executable, '-c', 'print("x"*10000)'), 2, 64)
        self.assertEqual(await checks.command((sys.executable, '-c', 'print("ok")'), 2), b'ok\n' if os.name == 'posix' else b'ok\r\n')

    async def test_7tg_never_infers_readiness(self):
        for state in ('running','stopped','unknown'):
            with patch.object(checks, 'process_only', AsyncMock(return_value=state)):
                self.assertEqual(await checks.seven(), checks.result(state,'unknown','not_checked'))

    def test_maintenance_gate_and_invalid_reply(self):
        self.assertEqual(checks.classify_status(self.status,123)['readiness'], 'ready')
        for fields in ({'token':'a'*32}, {'token':'b'*32,'committed':True},
                       {'running':False,'status':'unavailable'}):
            self.assertEqual(checks.classify_status(dict(self.status,**fields),123)['readiness'], 'not_ready')
        for fields in ({'pid':124}, {'version':True}, {'committed':True}, {'token':'wrong'},
                       {'running':False}, {'status':'released'}):
            with self.assertRaises(ValueError):
                checks.classify_status(dict(self.status,**fields),123)

    async def test_tcd_identity_change_and_maintenance_timeout(self):
        class Info:
            st_uid = 100
            st_mode = 0o40700
        class SocketInfo:
            st_uid = 100
            st_mode = 0o140600
        with patch.object(checks.os,'geteuid',return_value=100,create=True), \
             patch.object(Path,'lstat',side_effect=[Info(),SocketInfo()]), \
             patch.object(checks,'unit',AsyncMock(side_effect=[self.before,dict(self.before,InvocationID='b'*32)])), \
             patch.object(checks,'socket_reply',AsyncMock(return_value=self.status)) as reply:
            self.assertEqual((await checks.tcd_status())['readiness'],'unknown')
            self.assertEqual(reply.call_args.kwargs['request'],b'{"version":1,"action":"status"}\n')
            self.assertEqual(reply.call_args.kwargs['peer'],(123,100))
        class HelperInfo:
            st_mode = 0o140660
            st_uid = 0
            st_gid = 101
        with patch.object(Path,'lstat',return_value=HelperInfo()), \
             patch.object(checks.os,'getegid',return_value=101,create=True), \
             patch.object(checks,'socket_reply',AsyncMock(side_effect=TimeoutError)), \
             patch.object(checks,'process_only',AsyncMock(return_value='running')):
            self.assertEqual(await checks.tcd(),checks.result('running','unknown','readiness_timeout'))

    async def test_editor_http_and_readiness(self):
        page=(200,'text/html',b'<title>editor</title><script src="/app.mjs">')
        ready=(200,'application/json',b'{"ready":true}')
        for values, expected in (([ready,page],'ready'), ([(503,'application/json',b'{}'),page],'not_ready'),
                                 ([ready,(200,'text/html',b'wrong')],'not_ready'),
                                 ([TimeoutError(),page],'unknown'), ([OSError(),page],'unknown')):
            with patch.object(checks,'editor_http',AsyncMock(side_effect=values)):
                self.assertEqual((await checks.editor())['readiness'],expected)

    @unittest.skipUnless(os.name == 'posix', 'Linux peer credentials')
    async def test_actual_unix_peer_and_status_only(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'control.sock'
            seen=[]
            async def handle(r,w):
                try:
                    line = await r.readline()
                    if line:
                        seen.append(line)
                        w.write(json.dumps(self.status).encode()+b'\n')
                        await w.drain()
                finally:
                    w.close()
                    await w.wait_closed()
            server=await asyncio.start_unix_server(handle,str(path))
            try:
                result=await checks.socket_reply(path,request=b'{"version":1,"action":"status"}\n',
                                                  peer=(os.getpid(),os.geteuid()))
                self.assertEqual(result,self.status)
                with self.assertRaises(ValueError):
                    await checks.socket_reply(path,peer=(os.getpid()+1,os.geteuid()))
                self.assertEqual(seen[0],b'{"version":1,"action":"status"}\n')
            finally:
                server.close()
                await server.wait_closed()


class FixtureTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_redirects_and_redacted_observation(self):
        class Writer:
            raw=b''
            def write(self,data): self.raw+=data
            def close(self): pass
            async def drain(self): pass
            async def wait_closed(self): pass
        for route in (b'auth',b'same',b'cross',b'downgrade'):
            for auth in (None, transport_fixture.TOKEN, b'Bearer sensitive-synthetic-wrong'):
                writer=Writer()
                log=io.StringIO()
                with contextlib.redirect_stdout(log):
                    await transport_fixture.handle(reader(request(auth,target=transport_fixture.PREFIX+route)),writer)
                event=json.loads(log.getvalue())
                self.assertEqual(event['authorization_matches'],auth==transport_fixture.TOKEN)
                self.assertEqual(event['authorization_present'],auth is not None)
                self.assertNotIn('sensitive-synthetic-wrong',log.getvalue())
                self.assertNotIn(transport_fixture.TOKEN.decode(),log.getvalue())
                if route in transport_fixture.ROUTES:
                    self.assertIn(transport_fixture.ROUTES[route].encode(),writer.raw)
                else:
                    self.assertIn(b'200 OK' if auth==transport_fixture.TOKEN else b'401 Unauthorized',writer.raw)
        writer=Writer()
        with contextlib.redirect_stdout(io.StringIO()) as log:
            await transport_fixture.handle(reader(request(None,target=transport_fixture.PREFIX+b'same?url=https://evil.invalid')),writer)
        self.assertEqual(writer.raw,b'')
        self.assertEqual(log.getvalue(),'')
