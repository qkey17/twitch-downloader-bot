"""Disposable registry/files and local bot doubles; no Telegram/Twitch requests."""
import asyncio
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from telegram import Bot
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest
from telegram.request import HTTPXRequest

import test_result_registry as fixture
from src import html_sender as sender, html_cleanup as cleanup, ready_html, maintenance, main, video_fragments as video
from src.database import db_results as results, db_core
from src.twitch_api.video_hls import Quality, VideoError


class HtmlSenderTests(unittest.IsolatedAsyncioTestCase):
    plan = fixture.ResultRegistryTestCase.plan
    publish = fixture.ResultRegistryTestCase.publish
    ready = fixture.ResultRegistryTestCase.ready
    rows = fixture.ResultRegistryTestCase.rows
    change = fixture.ResultRegistryTestCase.change

    def setUp(self):
        fixture.ResultRegistryTestCase.setUp(self)
        self.enterContext(patch('src.chat_access.visibility', AsyncMock(return_value=True)))
        self.bot = SimpleNamespace(send_document=AsyncMock())
        self.app = SimpleNamespace(running=True, bot_data={}, bot=self.bot)
        sender.start_sender(self.app)
        self.service = self.app.bot_data[sender.SENDER_KEY]

    async def asyncTearDown(self):
        await self.service.close()

    def send(self, user=7, vod='123456789', **kwargs):
        return self.service.send(user, 1, vod, **kwargs)

    async def test_streams_pinned_generation_with_no_writer_or_live_transaction(self):
        old = self.ready()
        current = self.ready('new')
        captured = []
        async def upload(**kwargs):
            file = kwargs['document']; handle = file.input_file_content
            captured.append(handle)
            self.assertFalse(isinstance(handle, bytes))
            self.assertEqual(0, handle.tell())
            self.assertEqual(old.path().read_bytes(), handle.read(65536))
            self.assertEqual(f'chat_{old.vod_id}_{old.id}.html', file.filename)
            self.assertEqual(dict(connect_timeout=5,pool_timeout=2,write_timeout=60,read_timeout=30),
                             {k:v for k,v in kwargs.items() if k.endswith('_timeout')})
            # A new writer can commit while upload is in flight.
            con = db_core._connect()
            try:
                con.execute('BEGIN EXCLUSIVE');con.commit()
            finally:con.close()
            self.assertIsNone(results._recovery_lease(old.id))
        self.bot.send_document.side_effect = upload
        before = self.rows()
        self.assertEqual(sender.SendStatus.SENT, (await self.send(generation_id=old.id)).status)
        self.assertTrue(captured[0].closed)
        self.assertEqual(before, self.rows())
        self.assertEqual(current.id,results.get_ready_result(old.vod_id)['id'])
        lease = results._recovery_lease(old.id);self.assertIsNotNone(lease);lease.close()

    async def test_premium_revoked_during_file_preparation(self):
        plan = self.ready()
        entered, release = asyncio.Event(), asyncio.Event()
        role = ['delegate']
        original = sender.run_blocking
        async def io(fn, *args, **kwargs):
            if getattr(fn, '__name__', None) == 'open':
                entered.set()
                await release.wait()
            return await original(fn, *args, **kwargs)
        with patch('src.admin_access.role', side_effect=lambda _: role[0]), \
             patch('src.chat_access.visibility', AsyncMock(return_value=False)) as visible, \
             patch.object(sender, 'run_blocking', side_effect=io):
            task = asyncio.create_task(self.send(generation_id=plan.id))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                role[0] = None
            finally:
                release.set()
            self.assertEqual(sender.SendStatus.UNAVAILABLE, (await task).status)
            visible.assert_awaited_once()
        self.bot.send_document.assert_not_awaited()
        self.assertTrue(plan.path().is_file())

    async def test_real_size_boundary_and_no_unbounded_file_reads(self):
        plan = self.ready()
        size = FileSizeLimit.FILESIZE_UPLOAD
        with plan.path().open('wb') as f:f.truncate(size)
        digest = hashlib.sha256()
        with plan.path().open('rb') as f:
            while b:=f.read(65536):digest.update(b)
        self.change(plan.id,size_bytes=size,sha256=digest.hexdigest())
        async def upload(**kwargs):
            handle = kwargs['document'].input_file_content
            total = 0
            while b:=handle.read(65536):total+=len(b)
            self.assertEqual(size,total)
        self.bot.send_document.side_effect=upload
        fdopen = os.fdopen
        reads = []
        class BoundedFile:
            def __init__(self, handle): self.handle = handle
            def __getattr__(self, name): return getattr(self.handle, name)
            def read(self, n=-1):
                if n < 0 or n > 65536: raise AssertionError('Unbounded read')
                reads.append(n)
                return self.handle.read(n)
        with patch.object(ready_html.os, 'fdopen', side_effect=lambda *a,**k:BoundedFile(fdopen(*a,**k))):
            self.assertEqual(sender.SendStatus.SENT,(await self.send()).status)
        self.assertEqual(65536,max(reads))
        with plan.path().open('ab') as f:f.write(b'x')
        self.change(plan.id,size_bytes=size+1)
        self.assertEqual(sender.SendStatus.TOO_LARGE,(await self.send()).status)
        self.assertEqual(1,self.bot.send_document.await_count)

    async def test_existing_2959471111_size_reaches_loopback_as_multipart(self):
        vod = '2959471111'
        size = 79_881_460
        plan = self.ready(vod_id=vod)
        with plan.path().open('wb') as stream:
            stream.truncate(size)
        with plan.path().open('rb') as stream:
            expected = hashlib.file_digest(stream, 'sha256').hexdigest()
        self.change(plan.id, size_bytes=size, sha256=expected)

        seen = []

        async def receive(request):
            reader = await request.multipart()
            async for part in reader:
                if part.name != 'document':
                    continue
                digest = hashlib.sha256()
                total = 0
                while chunk := await part.read_chunk(65536):
                    digest.update(chunk)
                    total += len(chunk)
                seen.append((part.filename, total, digest.hexdigest()))
            return web.json_response({'ok': True, 'result': {
                'message_id': 1, 'date': 1, 'chat': {'id': 1, 'type': 'private'},
            }})

        app = web.Application()
        app.router.add_post('/bot123:fixture/sendDocument', receive)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = runner.addresses[0][1]
        http = HTTPXRequest()
        self.addAsyncCleanup(http.shutdown)
        self.app.bot = Bot('123:fixture', base_url=f'http://127.0.0.1:{port}/bot',
                           request=http, local_mode=True)

        with (patch.object(video, 'LOCAL_API_ROOT', self.root),
              patch.object(sender.shutil, 'disk_usage',
                           return_value=SimpleNamespace(free=video.RESERVE + video.WORK + 2 * size))):
            self.assertEqual(sender.SendStatus.SENT, (await self.send(vod=vod)).status)

        self.assertEqual([(f'chat_{vod}_{plan.id}.html', size, expected)], seen)
        self.assertEqual(0, self.service.local_budget().active)

    async def test_local_transport_limit_precedes_disk_budget(self):
        plan = self.ready()
        size = plan.path().stat().st_size
        self.bot.local_mode = True
        limit = SimpleNamespace(FILESIZE_UPLOAD_LOCAL_MODE=size)
        with (patch.object(sender, 'FileSizeLimit', limit),
              patch.object(sender.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)) as usage):
            self.assertEqual(sender.SendStatus.DISK_FULL, (await self.send()).status)
            usage.assert_called_once_with(video.LOCAL_API_ROOT)
            with plan.path().open('ab') as stream:
                stream.write(b'x')
            self.change(plan.id, size_bytes=size+1)
            usage.reset_mock()
            self.assertEqual(sender.SendStatus.TOO_LARGE, (await self.send()).status)
            usage.assert_not_called()
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(0, self.service.local_budget().active)

    async def test_local_concurrent_uploads_share_budget_with_video_admission(self):
        first = self.ready(vod_id='101')
        second = self.ready(vod_id='102')
        self.bot.local_mode = True
        video_spool = self.root / 'video'
        video_spool.mkdir()
        manager = video.VideoJobs(self.app, video_spool)
        self.app.bot_data[video.KEY] = manager
        started = asyncio.Event()
        release = asyncio.Event()

        async def upload(**kwargs):
            if 'chat_101_' in kwargs['document'].filename:
                started.set()
                await release.wait()
                raise BadRequest('synthetic failure')

        self.bot.send_document.side_effect = upload
        claim = 2 * first.path().stat().st_size
        free = SimpleNamespace(free=video.RESERVE + video.WORK + claim)
        with (patch.object(video, 'LOCAL_API_ROOT', self.root),
              patch.object(sender.shutil, 'disk_usage', return_value=free)):
            task = asyncio.create_task(self.send(1, '101'))
            try:
                await asyncio.wait_for(started.wait(), 3)
                self.assertEqual(claim, self.service.local_budget().active)
                self.assertFalse(manager.slot_ready())
                with self.assertRaisesRegex(VideoError, 'HTML'):
                    manager.admission(1, 1)
                self.assertEqual(sender.SendStatus.DISK_FULL, (await self.send(2, '102')).status)
                free.free += 2 * second.path().stat().st_size
                self.assertEqual(sender.SendStatus.SENT, (await self.send(2, '102')).status)
                self.assertEqual(claim, self.service.local_budget().active)
            finally:
                release.set()
                outcome = await task
            self.assertEqual(sender.SendStatus.TELEGRAM_ERROR, outcome.status)
            self.assertEqual(0, self.service.local_budget().active)
            manager.admission(1, 1)
            self.assertEqual(sender.SendStatus.SENT, (await self.send(2, '102')).status)

    async def test_local_html_defers_to_active_or_unsettled_video(self):
        self.ready()
        self.bot.local_mode = True
        manager = video.VideoJobs(self.app, self.root)
        self.app.bot_data[video.KEY] = manager
        video_task = asyncio.create_task(asyncio.Event().wait())
        manager.task = video_task
        try:
            self.assertEqual(sender.SendStatus.SENDER_BUSY, (await self.send()).status)
        finally:
            video_task.cancel()
            await asyncio.gather(video_task, return_exceptions=True)
        for state in ({'sending': {'size': 10}, 'settle_free': None},
                      {'sending': None, 'settle_free': [10]}):
            with patch.object(manager.state, 'read', return_value=state):
                self.assertEqual(sender.SendStatus.SENDER_BUSY, (await self.send()).status)
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(0, self.service.local_budget().active)

    async def test_rejects_missing_changed_unsafe_and_nonready_without_upload(self):
        plan=self.ready();original=self.rows()[0];data=plan.path().read_bytes()
        for fields in ({'managed':0},{'root':str(self.root)},{'filename':'../other.html'},
                       {'sha256':'0'*64},{'state':'unverified'},{'html_ref':'https://evil.invalid/chat.html'}):
            with self.subTest(fields=fields):
                # Remove current first to allow testing a non-ready historical record.
                con=db_core._connect()
                try:
                    with con:con.execute('DELETE FROM html_current')
                finally:con.close()
                self.change(plan.id,**fields)
                self.assertEqual(sender.SendStatus.UNAVAILABLE,
                                 (await self.send(generation_id=plan.id)).status)
                self.change(plan.id,**{k:original[k] for k in fields})
        plan.path().write_bytes(b'X'*len(data))
        self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send(generation_id=plan.id)).status)
        plan.path().unlink()
        self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send(generation_id=plan.id)).status)
        self.bot.send_document.assert_not_awaited()

    async def test_legacy_without_hash_requires_complete_html_envelope(self):
        plan=self.ready()
        self.change(plan.id,origin='legacy',sha256=None)
        self.assertEqual(sender.SendStatus.SENT,(await self.send()).status)
        plan.path().write_bytes(b'X'*plan.path().stat().st_size)
        self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send()).status)

    async def test_replacement_between_stat_and_open_is_not_sent(self):
        plan=self.ready();replacement=self.root/'replacement'
        replacement.write_bytes(plan.path().read_bytes())
        original_open=os.open
        replaced=False
        def racing_open(path,*args,**kwargs):
            nonlocal replaced
            if Path(path).name==plan.filename and not replaced:
                replaced=True
                os.replace(replacement,plan.path())
            return original_open(path,*args,**kwargs)
        with patch.object(ready_html.os,'open',side_effect=racing_open):
            self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send()).status)
        self.assertTrue(replaced);self.bot.send_document.assert_not_awaited()

    async def test_symlink_is_not_sent(self):
        plan=self.ready()
        plan.path().unlink()
        try:plan.path().symlink_to(self.root/'outside')
        except OSError:self.skipTest('OS does not permit symlinks')
        self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send()).status)

    async def test_sender_wins_cleanup_skips_then_can_delete_after_release(self):
        plan=self.plan(mode='public')
        self.publish(plan);plan.complete();plan.close()
        entered,release=asyncio.Event(),asyncio.Event()
        async def upload(**kwargs):entered.set();await release.wait()
        self.bot.send_document.side_effect=upload
        send=asyncio.create_task(self.send());await entered.wait()
        row=self.rows()[0]
        self.assertFalse(await asyncio.to_thread(cleanup._attempt,row))
        self.assertTrue(plan.path().exists())
        release.set();await send
        self.assertTrue(await asyncio.to_thread(cleanup._attempt,row))
        self.assertFalse(plan.path().exists())

    async def test_cleanup_wins_and_pending_intent_always_prevents_send(self):
        plan=self.plan(mode='public');self.publish(plan);plan.complete();plan.close()
        row=self.rows()[0]
        with cleanup._result_lease(row) as lease:
            self.assertIsNotNone(lease)
            self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send()).status)
            intent=cleanup._claim(row,cleanup._sample(row,None))
            self.assertEqual('pending',intent['phase'])
        self.assertEqual(sender.SendStatus.UNAVAILABLE,(await self.send()).status)
        self.bot.send_document.assert_not_awaited()

    async def test_limits_are_atomic_and_do_not_reserve_vod_slot(self):
        self.ready(vod_id='101');self.ready(vod_id='102');self.ready(vod_id='103')
        started=asyncio.Queue();release=asyncio.Event()
        async def upload(**kwargs):await started.put(True);await release.wait()
        self.bot.send_document.side_effect=upload
        a=asyncio.create_task(self.send(1,'101'));await started.get()
        self.assertEqual(sender.SendStatus.USER_BUSY,(await self.send(1,'103')).status)
        b=asyncio.create_task(self.send(2,'102'));await started.get()
        self.assertEqual(sender.SendStatus.SENDER_BUSY,(await self.send(3,'103')).status)
        self.assertNotIn('vod_global_operation',self.app.bot_data)
        release.set();await asyncio.gather(a,b)
        self.assertFalse(self.service.active);self.assertFalse(self.service.users)

    async def test_old_waiter_cannot_clear_a_new_send_reservation(self):
        self.ready(vod_id='101');self.ready(vod_id='102')
        old_done=asyncio.Event();finish_old=asyncio.Event();new_started=asyncio.Event();finish_new=asyncio.Event()
        original_shield=asyncio.shield
        first=True
        async def delayed_waiter(task):
            nonlocal first
            delay=isinstance(task, asyncio.Task) and task.get_name()=='tdb-html-upload' and first
            if delay:first=False
            result=await original_shield(task)
            if delay:old_done.set();await finish_old.wait()
            return result
        async def upload(**kwargs):
            if 'chat_102_' in kwargs['document'].filename:
                new_started.set();await finish_new.wait()
        self.bot.send_document.side_effect=upload
        with patch.object(sender.asyncio,'shield',side_effect=delayed_waiter):
            old=asyncio.create_task(self.send(7,'101'))
            new=None
            try:
                await asyncio.wait_for(old_done.wait(), 3)
                new=asyncio.create_task(self.send(7,'102'))
                await asyncio.wait_for(new_started.wait(), 3)
                finish_old.set();await old
                self.assertEqual(sender.SendStatus.USER_BUSY,(await self.send(7,'101')).status)
                finish_new.set();await new
            finally:
                finish_old.set();finish_new.set()
                await asyncio.gather(*(task for task in (old,new) if task is not None),return_exceptions=True)

    async def test_confirmed_rejection_releases_and_uncertain_requests_keep_reserve(self):
        from telegram.error import NetworkError, TimedOut
        plan = self.ready()
        handles = []
        self.bot.local_mode = True
        claim = 2 * plan.path().stat().st_size
        self.enterContext(patch.object(video, 'local_api_invocation', return_value='a' * 32))
        self.enterContext(patch.object(sender.shutil, 'disk_usage',
                                      return_value=SimpleNamespace(free=video.RESERVE + video.WORK + 8 * claim)))
        budget = self.service.local_budget()
        pending = 0
        for error, status, uncertain in (
            (BadRequest('synthetic'), sender.SendStatus.TELEGRAM_ERROR, False),
            (NetworkError('synthetic'), sender.SendStatus.TELEGRAM_ERROR, True),
            (TimedOut(), sender.SendStatus.TIMEOUT, True),
            (NetworkError('Request Entity Too Large (413)'), sender.SendStatus.TOO_LARGE, False),
            (BadRequest('No space left on device'), sender.SendStatus.DISK_FULL, False),
        ):
            async def upload(**kwargs):
                handles.append(kwargs['document'].input_file_content)
                self.assertEqual(claim, budget.active)
                raise error
            self.bot.send_document.side_effect = upload
            outcome = await self.send()
            self.assertEqual((status, uncertain), (outcome.status, outcome.uncertain))
            pending += claim if uncertain else 0
            self.assertEqual((0, pending), (budget.active, budget.pending))
        entered = asyncio.Event()
        unwound = asyncio.Event()

        async def wait(**kwargs):
            handle = kwargs['document'].input_file_content
            handles.append(handle)
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.assertFalse(handle.closed)
                self.assertEqual(claim, budget.active)
                await asyncio.sleep(.01)
                unwound.set()

        self.bot.send_document.side_effect = wait
        with patch.object(sender, 'SEND_DEADLINE', .25):
            self.assertEqual(sender.SendStatus.TIMEOUT, (await self.send()).status)
        pending += claim
        self.assertEqual(pending, budget.pending)
        self.assertTrue(unwound.is_set())
        entered.clear()
        unwound.clear()
        task = asyncio.create_task(self.send())
        await entered.wait()
        task.cancel()
        await asyncio.sleep(.001)
        task.cancel()  # Repeated waiter cancellation must still drain.
        result = await task
        self.assertEqual(sender.SendStatus.CANCELLED, result.status)
        self.assertTrue(result.uncertain)
        self.assertTrue(unwound.is_set())
        self.assertTrue(all(h.closed for h in handles))
        self.assertEqual(7, self.bot.send_document.await_count)
        self.assertEqual((0, pending + claim), (budget.active, budget.pending))
        lease = results._recovery_lease(plan.id)
        self.assertIsNotNone(lease)
        lease.close()

    async def test_pending_budget_survives_restart_and_allows_only_spare_capacity(self):
        from telegram.error import NetworkError
        first = self.ready(vod_id='101')
        second = self.ready(vod_id='102')
        claim = 2 * first.path().stat().st_size
        second_claim = 2 * second.path().stat().st_size
        floor = video.RESERVE + video.WORK
        self.bot.local_mode = True
        manager = video.VideoJobs(self.app, self.root)
        self.app.bot_data[video.KEY] = manager
        invocation = 'a' * 32
        free = SimpleNamespace(free=floor + claim)
        self.enterContext(patch.object(video, 'local_api_invocation', side_effect=lambda: invocation))
        self.enterContext(patch.object(video, 'LOCAL_API_ROOT', self.root))
        self.enterContext(patch.object(video.Budget, 'memory'))
        self.enterContext(patch.object(sender.shutil, 'disk_usage', return_value=free))
        self.bot.send_document.side_effect = NetworkError('connection closed')
        self.assertTrue((await self.send(1, '101')).uncertain)
        await self.service.local_budget().probe_pending()
        self.assertEqual('a' * 32, self.service.local_budget().invocation)
        await self.service.close()
        sender.start_sender(self.app)
        self.service = self.app.bot_data[sender.SENDER_KEY]
        budget = self.service.local_budget()
        self.assertEqual((0, claim, 'a' * 32), (budget.active, budget.pending, budget.invocation))
        self.bot.send_document.side_effect = None
        self.assertEqual(sender.SendStatus.DISK_FULL, (await self.send(2, '102')).status)

        quality = Quality('720p', 8, 'https://fixture.invalid/index.m3u8')

        def start_video():
            return manager.start(1, 1, (0, 4), quality, AsyncMock(), vod='101', duration=4)

        with patch.object(manager, 'launch', return_value='admitted') as launch:
            free.free = floor + claim - 1
            self.assertFalse(manager.slot_ready())
            with self.assertRaisesRegex(VideoError, 'свободного места'):
                start_video()
            launch.assert_not_called()
            free.free += 1
            self.assertTrue(manager.slot_ready())
            self.assertEqual(claim, manager.budget().html_pending)
            self.assertEqual('admitted', start_video())
            launch.assert_called_once()
        manager.state.save(None)
        free.free += second_claim
        self.assertEqual(sender.SendStatus.SENT, (await self.send(2, '102')).status)
        self.assertEqual(claim, budget.pending)

        # A failed service probe is not evidence that the old writes stopped.
        invocation = None
        free.free = floor + second_claim
        self.assertEqual(sender.SendStatus.DISK_FULL, (await self.send(2, '102')).status)
        self.assertEqual(claim, budget.pending)

        invocation = 'b' * 32
        self.assertEqual(sender.SendStatus.SENT, (await self.send(2, '102')).status)
        self.assertTrue(manager.slot_ready())
        self.assertEqual((0, 0), (budget.active, budget.pending))
        self.assertFalse(budget.path.exists())

    async def test_crash_after_claim_requires_a_confirmed_successor_invocation(self):
        self.ready()
        self.bot.local_mode = True
        invocation = 'b' * 32
        self.enterContext(patch.object(video, 'local_api_invocation', side_effect=lambda: invocation))
        budget = self.service.local_budget()
        budget.claim(800)
        # The process died before recording either the result or the invocation.
        sender.start_sender(self.app)
        self.service = self.app.bot_data[sender.SENDER_KEY]
        recovered = self.service.local_budget()
        self.assertEqual((0, 800, None), (recovered.active, recovered.pending, recovered.invocation))
        await recovered.probe_pending()
        self.assertEqual((800, 'b' * 32), (recovered.pending, recovered.invocation))
        await recovered.probe_pending()
        self.assertEqual(800, recovered.pending)
        invocation = 'c' * 32
        await recovered.probe_pending()
        self.assertEqual(0, recovered.pending)
        self.assertFalse(recovered.path.exists())

    async def test_cancellation_joins_preparation_before_closing_owned_resources(self):
        self.ready();entered=threading.Event();release=threading.Event();exited=threading.Event()
        original=ready_html.ReadyHtml.open
        def prepare(owned,stop):
            original(owned,stop);entered.set()
            try:release.wait(3)
            finally:exited.set()
        with patch.object(ready_html.ReadyHtml,'open',prepare):
            task=asyncio.create_task(self.send())
            self.assertTrue(await asyncio.to_thread(entered.wait,3))
            task.cancel();await asyncio.sleep(.01)
            self.assertFalse(task.done());self.assertTrue(self.service.active)
            release.set();self.assertEqual(sender.SendStatus.CANCELLED,(await task).status)
        self.assertTrue(exited.is_set());self.bot.send_document.assert_not_awaited()

    async def test_maintenance_and_shutdown_join_uploads_before_ready(self):
        plan=self.ready();entered=asyncio.Event();exited=asyncio.Event();handles=[]
        async def upload(**kwargs):
            handle=kwargs['document'].input_file_content;handles.append(handle);entered.set()
            try:await asyncio.Event().wait()
            finally:await asyncio.sleep(.01);exited.set()
        self.bot.send_document.side_effect=upload
        task=asyncio.create_task(self.send());await entered.wait()
        gate=maintenance.Coordinator(self.app,AsyncMock(),AsyncMock())
        self.assertEqual('busy',(await gate.command('prepare','a'*32,object()))['status'])
        with patch.object(main,'stop_maintenance',AsyncMock()),patch.object(main,'stop_cleanup',AsyncMock()):
            self.app.running=False
            await main.post_stop(self.app)
        result=await task
        self.assertEqual(sender.SendStatus.SHUTDOWN,result.status)
        self.assertTrue(exited.is_set());self.assertTrue(handles[0].closed)
        self.assertFalse(self.service.active)
        self.assertEqual(sender.SendStatus.ADMISSION_CLOSED,(await self.send()).status)
        await self.service.close()  # Idempotent.
        self.app.running=True
        self.assertEqual('ready',(await gate.command('prepare','a'*32,object()))['status'])

    async def test_closed_admission_and_stopped_app_do_not_start_work(self):
        self.app.bot_data[maintenance.GATE_KEY]='fence'
        self.assertEqual(sender.SendStatus.ADMISSION_CLOSED,(await self.send()).status)
        self.app.bot_data.clear();self.app.running=False
        self.assertEqual(sender.SendStatus.ADMISSION_CLOSED,(await self.send()).status)
        self.bot.send_document.assert_not_awaited()

    async def test_real_ptb_stop_cancels_upload_even_when_tracked_handler_awaits_it(self):
        self.ready()
        app=main.Application.builder().application_class(main.TcdApplication).token('123:synthetic').build()
        app._running=True
        sender.start_sender(app)
        service=app.bot_data[sender.SENDER_KEY]
        entered=asyncio.Event();exited=asyncio.Event();handles=[]
        async def upload(_bot,**kwargs):
            handle=kwargs['document'].input_file_content;handles.append(handle);entered.set()
            try:await asyncio.Event().wait()
            finally:await asyncio.sleep(.01);exited.set()
        try:
            with patch.object(type(app.bot),'send_document',new=upload):
                handler=app.create_task(service.send(7,1,'123456789'))
                await entered.wait()
                await asyncio.wait_for(app.stop(),2)
                self.assertEqual(sender.SendStatus.SHUTDOWN,(await handler).status)
                self.assertTrue(exited.is_set());self.assertTrue(handles[0].closed)
                self.assertFalse(app.running);self.assertFalse(service.active)
        finally:
            await service.close()
            for request in app.bot._request:await request.shutdown()
