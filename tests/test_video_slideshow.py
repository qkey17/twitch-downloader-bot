import asyncio
from email.parser import BytesParser
from email.policy import default
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from telegram import Bot
from telegram.request import HTTPXRequest

from src import telegram_api, video_fragments as jobs, video_slideshow as rich


class SlideshowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'part.mp4'
        self.calls = []
        self.failure = None
        async def check_stream(req):
            self.assertIsInstance(req.stream, telegram_api._VideoMultipartStream)
            self.assertIn('content-length', req.headers)

        transport = HTTPXRequest(httpx_kwargs=dict(
            trust_env=False, transport=httpx.MockTransport(self.api),
            event_hooks={'request': [telegram_api._stream_video_upload, check_stream]}))
        self.addAsyncCleanup(transport.shutdown)
        bot = Bot('123:fixture', request=transport, base_url=telegram_api.LOCAL_BASE_URL, local_mode=True)
        self.manager = jobs.VideoJobs(SimpleNamespace(bot=bot), self.root)
        self.manager.task = asyncio.get_running_loop().create_future()
        self.manager.sending = True
        self.manager.active_owner = 7
        self.op = self.manager.operation = dict(
            version=1, id='a'*32, owner=7, chat=7, vod='123', delivery=rich.FORMAT,
            interval=[0, 12], duration=12, total=3, cursor=0, confirmed=[], sending=None,
            settle_free=None, quality=['1080p · 60 fps', 100, 60], card='🎬 A &amp; B\n🗓 дата')

    async def api(self, req):
        self.assertEqual(('127.0.0.1', 8081), (req.url.host, req.url.port))
        body = await req.aread()
        parts = BytesParser(policy=default).parsebytes(
            b'Content-Type: '+req.headers['content-type'].encode()+b'\r\n\r\n'+body)
        fields = {p.get_param('name', header='content-disposition'): p for p in parts.iter_parts()}
        self.assertEqual(1, sum(bool(p.get_filename()) for p in parts.iter_parts()))
        self.assertEqual(self.output.read_bytes(), fields['clip'].get_payload(decode=True))
        self.assertEqual(b'7', fields['chat_id'].get_payload(decode=True))
        data = json.loads(fields['rich_message'].get_payload(decode=True))
        blocks = data['blocks']
        nums = [blocks[1]] if blocks[1]['type'] == 'video' else blocks[1]['blocks']
        edit = 'message_id' in fields
        method = req.url.path.rsplit('/', 1)[1]
        self.assertEqual('editMessageText' if edit else 'sendRichMessage', method)
        self.calls.append((method, data, [v['video']['media'] for v in nums]))
        self.assertEqual('attach://clip', nums[-1]['video']['media'])
        if self.failure == 'timeout':
            raise httpx.ReadTimeout('fixture')
        mid = int(fields['message_id'].get_payload(decode=True)) if edit else len(self.calls)
        for block in nums:
            fid = block['video']['media']
            if fid == 'attach://clip':
                fid = f'video_{len(self.calls)}'
            block['video'] = dict(file_id=fid, file_size=self.output.stat().st_size)
        if self.failure == 'prefix':
            nums[0]['video']['file_id'] = 'wrong'
        result = dict(chat=dict(id=7, type='private'), message_id=mid, rich_message=data)
        return httpx.Response(200, json=dict(ok=True, result=result))

    def prepare(self):
        n = self.op['cursor']
        self.output.write_bytes(f'fixture{n}'.encode())
        self.op.update(settle_free=None, sending=dict(number=n+1, start=str(n*4), end=str(n*4+4), next=n+1,
                                                     disk_free=[100], nonce='fixture', size=self.output.stat().st_size))
        self.manager.state.save(self.op)

    async def append(self):
        self.prepare()
        await rich.append(self.manager, self.op, self.output)
        self.op = self.manager.operation = self.manager.state.read()

    async def test_append_and_reload(self):
        for _ in range(3):
            await self.append()
        self.assertEqual([['attach://clip'], ['video_1', 'attach://clip'],
                          ['video_1', 'video_2', 'attach://clip']], [c[2] for c in self.calls])
        self.assertEqual([1, 1, 1], [p['message_id'] for p in self.op['confirmed']])
        self.assertEqual(3, self.op['cursor'])
        self.assertIsNone(self.op['sending'])
        blocks = self.calls[-1][1]['blocks']
        self.assertIn('A & B\n🗓 дата\n📺 1080p · 60 fps', blocks[0]['text'])
        self.assertIn('Готово', blocks[0]['text'])
        self.assertEqual('slideshow', blocks[1]['type'])
        self.assertEqual(['00:00:00 — 00:00:04', '00:00:04 — 00:00:08', '00:00:08 — 00:00:12'],
                         [b['caption']['text'] for b in blocks[1]['blocks']])

    async def test_rollover(self):
        self.op.update(total=52, duration=208, interval=[0, 208])
        for _ in range(52):
            await self.append()
        self.assertEqual([50, 1, 2], [len(c[2]) for c in self.calls[-3:]])
        self.assertEqual(['video_51', 'attach://clip'], self.calls[-1][2])
        self.assertEqual([1]*50+[51, 51], [p['message_id'] for p in self.op['confirmed']])

    async def test_uncertain_send_never_advances(self):
        await self.append()
        for failure in ('timeout', 'prefix'):
            self.prepare()
            self.failure = failure
            with self.assertRaises(jobs.hls.VideoError):
                await rich.append(self.manager, self.op, self.output)
            self.assertEqual(self.op, self.manager.state.read())
            self.assertEqual(1, self.op['cursor'])
            self.op = self.manager.operation = self.manager.state.read()
            with self.assertRaises(jobs.hls.VideoError):
                await rich.append(self.manager, self.op, self.output)
        self.assertEqual(3, len(self.calls))

    async def test_rejects_foreign_and_legacy(self):
        self.assertFalse(rich.enabled(dict(self.op, live=True)))
        self.assertFalse(rich.enabled(dict(self.op, interval=[1, 12])))
        self.prepare()
        self.op.update(owner=8, chat=8)
        with self.assertRaises(jobs.hls.VideoError):
            await rich.append(self.manager, self.op, self.output)
        self.op.pop('delivery')
        self.assertFalse(rich.enabled(self.op))
        self.assertFalse(self.calls)

    async def test_atomic_save_failure(self):
        self.prepare()
        save = self.manager.state.save
        def fail_commit(op):
            if op['sending'] is None:
                raise OSError
            save(op)
        with patch.object(self.manager.state, 'save', side_effect=fail_commit):
            with self.assertRaises(OSError):
                await rich.append(self.manager, self.op, self.output)
        self.assertEqual(1, len(self.calls))
        self.assertEqual(self.op, self.manager.state.read())
        self.assertEqual(0, self.op['cursor'])
