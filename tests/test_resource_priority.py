"""Exercise the v2 contract with independent Linux open file descriptions."""

import asyncio
import errno
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src import resource_slot
from src.chat_spool import ChatSpool
from src.maintenance import Coordinator
from src.twitch_api import fetch_comments
from src.twitch_api.client import TwitchAPIError
from src.vod_scheduler import Job, KEY, Scheduler
from src.workers import download_worker


PEER = """
import fcntl, sys
def probe():
    with open(sys.argv[1], 'r+b') as demand:
        try: fcntl.flock(demand, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return False
    return True
if not probe():
    print('demand', flush=True)
    sys.exit(0)
print('checked', flush=True)
input()
with open(sys.argv[2], 'r+b') as resource:
    try: fcntl.flock(resource, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('resource_busy', flush=True)
        sys.exit(0)
    print('locked', flush=True)
    input()
    if not probe():
        print('yield', flush=True)
        sys.exit(0)
    print('admitted', flush=True)
    input()
print('finished', flush=True)
"""

TCD = """
import asyncio, os, sys
from src.resource_slot import ResourceSlot
async def hold():
    slot = ResourceSlot(sys.argv[1], uid=os.getuid(), group=os.getgid(), protocol='v2')
    checks = 0
    def check():
        nonlocal checks
        checks += 1
        if checks == 2:  # Main is held by the test, so the second turn follows publication.
            print('pending', flush=True)
    async with slot.hold('independent', timeout=5, check=check):
        await asyncio.sleep(5)
asyncio.run(hold())
"""


@unittest.skipUnless(sys.platform == 'linux', 'requires Linux flock and procfs')
class PriorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'locks'
        root.mkdir()
        root.chmod(0o750)
        self.main = root / 'resource.lock'
        self.demand = root / 'tcd-demand.lock'
        for p in (self.main, self.demand):
            p.touch()
            p.chmod(0o660)
        self.slot = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid(), protocol='v2')

    async def process(self, code, *paths):
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', code, *map(str, paths),
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.retire, child)
        return child

    async def retire(self, child):
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(child.wait(), 3)

    async def response(self, child, expected):
        self.assertEqual(expected.encode() + b'\n', await asyncio.wait_for(child.stdout.readline(), 3))

    async def advance(self, child, expected):
        child.stdin.write(b'\n')
        await child.stdin.drain()
        await self.response(child, expected)

    async def peer(self):
        return await self.process(PEER, self.demand, self.main)

    def probe(self, path, *, shared=False):
        import fcntl
        with path.open('r+b') as handle:
            try:
                fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    async def pending(self):
        for _ in range(100):
            if not self.probe(self.demand):
                return
            await asyncio.sleep(.01)
        self.fail('TCD did not publish demand')

    async def test_peer_yields_when_tcd_publishes_before_first_check(self):
        async with self.slot.hold('active'):
            await self.response(await self.peer(), 'demand')
        child = await self.peer()
        await self.response(child, 'checked')
        await self.advance(child, 'locked')
        await self.advance(child, 'admitted')
        await self.advance(child, 'finished')

    async def test_demand_between_peer_checks_overrides_its_first_probe(self):
        import fcntl
        child = await self.peer()
        await self.response(child, 'checked')
        with self.demand.open('r+b') as request:
            fcntl.flock(request, fcntl.LOCK_SH | fcntl.LOCK_NB)
            await self.advance(child, 'locked')
            await self.advance(child, 'yield')
            self.assertEqual(0, await asyncio.wait_for(child.wait(), 3))
            async with self.slot.hold('tcd'):
                self.assertFalse(self.probe(self.main))

    async def test_peer_rechecks_after_resource_lock_and_keeps_admitted_emote(self):
        for already_admitted in (False, True):
            with self.subTest(already_admitted=already_admitted):
                child = await self.peer()
                await self.response(child, 'checked')
                await self.advance(child, 'locked')
                if already_admitted:
                    await self.advance(child, 'admitted')
                entered, release = asyncio.Event(), asyncio.Event()

                async def operation():
                    async with self.slot.hold('tcd', timeout=3):
                        entered.set()
                        await release.wait()

                task = asyncio.create_task(operation())
                try:
                    await self.pending()
                    self.assertFalse(entered.is_set())
                    await self.advance(child, 'finished' if already_admitted else 'yield')
                    await asyncio.wait_for(entered.wait(), 2)
                    await self.response(await self.peer(), 'demand')
                finally:
                    release.set()
                    await asyncio.wait_for(task, 4)
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))

    async def test_exclusive_probe_delays_demand_without_taking_resource_and_respects_deadline(self):
        import fcntl
        with self.demand.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
                async with self.slot.hold('blocked-demand', timeout=.08):
                    self.fail('unexpected admission')
            self.assertTrue(self.probe(self.main))
        self.assertTrue(self.probe(self.demand))

    async def test_independent_processes_and_local_waiters_release_only_their_own_demand(self):
        import fcntl
        with self.main.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            actors = [await self.process(TCD, self.main) for _ in range(2)]
            for actor in actors:
                await self.response(actor, 'pending')
            actors[0].send_signal(signal.SIGKILL)
            self.assertEqual(-signal.SIGKILL, await asyncio.wait_for(actors[0].wait(), 3))
            self.assertFalse(self.probe(self.demand))
            tasks = [asyncio.create_task(self.wait_for_local()) for _ in range(2)]
            await asyncio.sleep(0)
            self.assertEqual(2, len(self.slot.waiters))
            actors[1].send_signal(signal.SIGKILL)
            self.assertEqual(-signal.SIGKILL, await asyncio.wait_for(actors[1].wait(), 3))
            self.assertFalse(self.probe(self.demand))
            for index, task in enumerate(tasks):
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(index == 1, self.probe(self.demand))
        self.assertTrue(self.probe(self.main))

    async def wait_for_local(self):
        async with self.slot.hold('queued', timeout=4):
            self.fail('unexpected local admission')

    async def test_maintenance_and_shutdown_release_waiting_demand(self):
        import fcntl
        paused = False
        self.slot.admit = lambda: not paused
        with self.main.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for shutdown in (False, True):
                task = asyncio.create_task(self.wait_for_local())
                await self.pending()
                if shutdown:
                    self.slot.close_admission()
                else:
                    paused = True
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'admission_closed'):
                    await asyncio.wait_for(task, 1)
                self.assertTrue(self.probe(self.demand))
                paused = False

    async def test_missing_bad_permissions_and_replaced_inodes_refuse_both_files(self):
        for path in (self.main, self.demand):
            with self.subTest(path=path.name):
                async with self.slot.hold('establish'):
                    pass
                held = path.with_name('parked')
                path.rename(held)
                with self.assertRaises(resource_slot.SlotUnavailable):
                    async with self.slot.hold('missing'):
                        self.fail('admitted missing file')
                path.touch()
                path.chmod(0o600)
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'invalid_inode'):
                    async with self.slot.hold('bad-mode'):
                        self.fail('admitted wrong mode')
                path.chmod(0o660)
                with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'replaced_inode'):
                    async with self.slot.hold('replaced'):
                        self.fail('admitted replaced file')
                path.unlink()
                held.rename(path)
                self.assertTrue(self.probe(self.main))
                self.assertTrue(self.probe(self.demand))

    async def test_free_v2_phases_never_start_a_retry_or_cooldown(self):
        for phase in ('source_probe_and_scan', 'mp4_mux', 'snapshot-verify', 'deploy-check'):
            with patch.object(resource_slot.random, 'uniform', side_effect=AssertionError('unexpected wait')):
                async with self.slot.hold(phase, timeout=.1):
                    self.assertFalse(self.probe(self.demand))
            self.assertTrue(self.probe(self.demand))
            self.assertTrue(self.probe(self.main))

    async def test_flock_error_on_each_file_refuses_before_work(self):
        import fcntl
        flock = fcntl.flock
        for path in (self.main, self.demand):
            with self.subTest(path=path.name):
                inode = path.stat().st_ino

                def fail_target(fd, flags):
                    if os.fstat(fd).st_ino == inode:
                        raise OSError(errno.EIO, 'fixture')
                    return flock(fd, flags)

                with patch.object(fcntl, 'flock', fail_target):
                    with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'invalid_or_unavailable_lock'):
                        async with self.slot.hold('broken-flock'):
                            self.fail('admitted after a flock error')
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))

    async def test_intermediate_policy_publishes_demand_and_keeps_the_second(self):
        slot = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid(),
                                         protocol='v2-demand', cooldown=0)
        async with slot.hold('first'):
            self.assertFalse(self.probe(self.demand))
        self.assertTrue(self.probe(self.demand))
        with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
            async with slot.hold('second', timeout=.1):
                self.fail('intermediate policy dropped the cooldown')
        self.assertTrue(self.probe(self.demand))

    async def test_local_fifo_handoff_wakes_without_waiting_for_the_retry_interval(self):
        order = []

        async def queued(number):
            async with self.slot.hold('queued', timeout=1):
                order.append(number)

        with patch.object(resource_slot.random, 'uniform', return_value=10):
            async with self.slot.hold('active'):
                tasks = [asyncio.create_task(queued(number)) for number in (1, 2)]
                await asyncio.sleep(0)
                self.assertEqual(3, len(self.slot.waiters))
            await asyncio.wait_for(asyncio.gather(*tasks), .5)
        self.assertEqual([1, 2], order)
        self.assertTrue(self.probe(self.demand))

    def open_lock_fds(self):
        paths = {str(self.main), str(self.demand)}
        links = []
        for fd in Path('/proc/self/fd').iterdir():
            try:
                target = os.readlink(fd)
            except FileNotFoundError:
                continue
            if target in paths:
                links.append(fd)
        return links

    async def test_demand_reservations_release_only_their_own_refs(self):
        for protocol in ('v2-demand', 'v2'):
            with self.subTest(protocol=protocol):
                slot = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid(),
                                                  protocol=protocol)
                with patch.object(resource_slot.random, 'uniform', side_effect=AssertionError('free demand waited')):
                    async with slot.reserve_demand() as reserved:
                        self.assertTrue(reserved)
                        self.assertFalse(self.probe(self.demand))
                        self.assertTrue(self.probe(self.main))
                        fds = self.open_lock_fds()
                        self.assertEqual(1, len(fds))
                        self.assertFalse(os.get_inheritable(int(fds[0].name)))
                        async with slot.reserve_demand():
                            async with slot.hold('a-normal-section'):
                                self.assertFalse(self.probe(self.main))
                            self.assertTrue(self.probe(self.main))
                            self.assertFalse(self.probe(self.demand))
                        self.assertFalse(self.probe(self.demand))
                        self.assertEqual(fds, self.open_lock_fds())
                self.assertTrue(self.probe(self.demand))
                self.assertFalse(self.open_lock_fds())

    async def test_demand_reservation_disabled_in_v1_and_off(self):
        v1 = resource_slot.ResourceSlot(self.main, uid=os.getuid(), group=os.getgid())
        for slot in (None, v1):
            with patch.object(resource_slot, '_slot', slot):
                async with resource_slot.reserve_demand() as reserved:
                    self.assertFalse(reserved)
                    self.assertTrue(self.probe(self.main))
                    self.assertTrue(self.probe(self.demand))
                    self.assertFalse(self.open_lock_fds())

    async def test_blocked_demand_is_cancelled_and_policy_checked_after_acquire(self):
        import fcntl

        with self.demand.open('r+b') as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
                async with self.slot.reserve_demand(timeout=.02):
                    self.fail('admitted under a conflicting probe')
            trying = asyncio.Event()

            async def reserve():
                async with self.slot.reserve_demand(check=trying.set):
                    self.fail('admitted under a conflicting probe')

            task = asyncio.create_task(reserve())
            await asyncio.wait_for(trying.wait(), 2)
            self.assertTrue(self.probe(self.main))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(1, len(self.open_lock_fds()))

        self.slot.admit = self.probe_demand_admission
        with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'admission_closed'):
            async with self.slot.reserve_demand():
                self.fail('admitted after policy invalidation')
        self.assertTrue(self.probe(self.demand))
        self.assertFalse(self.open_lock_fds())

    def probe_demand_admission(self):
        # The check changes outcome only after a shared demand lock was taken.
        return self.probe(self.demand)

    @staticmethod
    def comment_page(start, count, cursor=None):
        return ([{'node': {'id': str(i), 'commenter': {'displayName': 'reader'},
                           'message': {'fragments': [{'text': str(i)}]}}}
                 for i in range(start, start + count)], cursor, cursor is not None)

    def start_worker(self, pages, *, progress=None, html=None, reservation_wait=None):
        root = self.main.parent.parent
        app = SimpleNamespace(bot_data={'aiohttp': object()}, running=True)
        context = SimpleNamespace(application=app, user_data={})
        metadata = SimpleNamespace(title='fixture', channel='test', length_seconds=10, created_at=None,
                                   thumbnail_preview_url=None, thumbnail_full_url=None)

        async def work():
            with patch.object(resource_slot, '_slot', self.slot), \
                 patch.object(resource_slot, 'check_chat'), \
                 patch.object(download_worker, 'OUT_DIR', root/'out'), \
                 patch.object(download_worker, 'SPOOL_DIR', root/'spools'), \
                 patch.object(download_worker, 'SPOOL_BATCH_MESSAGES', 3), \
                 patch.object(download_worker, 'COMMENT_WAIT',
                              reservation_wait if reservation_wait is not None else download_worker.COMMENT_WAIT), \
                 patch.object(download_worker, 'get_client_id', return_value='fixture'), \
                 patch.object(download_worker, 'fetch_vod_meta', new=AsyncMock(return_value=metadata)), \
                 patch.object(download_worker, 'make_progress_updater', return_value=progress or AsyncMock()), \
                 patch.object(download_worker, 'build_html_result', new=html or AsyncMock(return_value=([], None))), \
                 patch.object(fetch_comments, 'gql_fetch_page', side_effect=pages), \
                 patch.object(fetch_comments, '_sleep_with_cancel', new=AsyncMock()):
                return await download_worker.download_and_send(context, 1, 2, 'url', '123', 'html_online')

        task = asyncio.create_task(work())
        self.addAsyncCleanup(self.drain_worker, task)
        return app, task

    async def drain_worker(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_chat_reserves_demand_through_pages_and_last_sqlite_batch(self):
        first_page, next_page, return_next = (asyncio.Event() for _ in range(3))
        child = await self.peer()
        await self.response(child, 'checked')
        await self.advance(child, 'locked')
        await self.advance(child, 'admitted')
        batches = []
        insert = ChatSpool.append_batch

        async def pages(**request):
            self.assertFalse(self.probe(self.demand))
            if request['cursor'] is None:
                first_page.set()
                return self.comment_page(0, 3, 'next')
            self.assertTrue(self.probe(self.main))
            next_page.set()
            await return_next.wait()
            return self.comment_page(3, 2)

        def append(spool, batch, cancelled):
            self.assertFalse(self.probe(self.main))
            self.assertFalse(self.probe(self.demand))
            insert(spool, batch, cancelled)
            batches.append(len(batch))

        async def progress(messages, users, *, done):
            if done:
                self.assertEqual((5, 1), (messages, users))
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))

        async def html(**kwargs):
            self.assertTrue(self.probe(self.demand))
            self.assertEqual(list(map(str, range(5))), [r['text'] for r in kwargs['chat_rows'].iter_rows()])
            return [], None

        with patch.object(ChatSpool, 'append_batch', append):
            _, task = self.start_worker(pages, progress=progress, html=html)
            await asyncio.wait_for(first_page.wait(), 3)
            # The emote retains its exclusive slot even though the chat has published demand.
            self.assertFalse(self.probe(self.main))
            self.assertFalse(self.probe(self.demand))
            await self.advance(child, 'finished')
            await asyncio.wait_for(next_page.wait(), 3)
            self.assertEqual([3], batches)
            self.assertTrue(self.probe(self.main))
            await self.response(await self.peer(), 'demand')
            return_next.set()
            _, stats, _, _ = await asyncio.wait_for(task, 3)

        self.assertEqual([3, 2], batches)
        self.assertEqual(5, stats['messages'])
        self.assertFalse(self.open_lock_fds())
        child = await self.peer()
        await self.response(child, 'checked')
        await self.advance(child, 'locked')
        await self.advance(child, 'admitted')
        await self.advance(child, 'finished')

    async def test_active_chat_releases_demand_on_fetch_error_timeout_cancel_and_shutdown(self):
        for outcome in ('error', 'timeout', 'cancel', 'shutdown'):
            with self.subTest(outcome=outcome):
                waiting, response = asyncio.Event(), asyncio.Event()

                async def pages(**request):
                    if request['cursor'] is None:
                        return self.comment_page(0, 3, 'next')
                    waiting.set()
                    await response.wait()
                    raise TwitchAPIError('fixture failure')

                app, task = self.start_worker(pages, reservation_wait=.2 if outcome == 'timeout' else None)
                await asyncio.wait_for(waiting.wait(), 3)
                self.assertFalse(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))
                if outcome == 'error':
                    response.set()
                    expected = TwitchAPIError
                elif outcome == 'timeout':
                    expected = TimeoutError
                elif outcome == 'cancel':
                    task.cancel()
                    expected = asyncio.CancelledError
                else:
                    manager = Scheduler(app)
                    manager.jobs['job'] = Job('job', 1, '123', state='running', task=task)
                    app.bot_data[KEY] = manager
                    coordinator = Coordinator(app, AsyncMock(), AsyncMock())
                    self.assertEqual('busy', (await coordinator.command('prepare', 'token', object()))['status'])
                    self.slot.close_admission()
                    await asyncio.wait_for(manager.close(), 3)
                    expected = asyncio.CancelledError

                with self.assertRaises(expected):
                    await asyncio.wait_for(task, 3)
                self.assertTrue(self.probe(self.demand))
                self.assertTrue(self.probe(self.main))
                self.assertFalse(self.open_lock_fds())
                self.assertFalse(list((self.main.parent.parent/'spools').glob('tdb-spool-*')))

    async def test_cancel_does_not_release_demand_or_slot_before_sqlite_exits(self):
        writing = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        async def pages(**request):
            return self.comment_page(0, 1)

        def append(spool, batch, cancelled):
            loop.call_soon_threadsafe(writing.set)
            if not release.wait(4):
                raise AssertionError('test did not release writer')
            raise OSError('fixture writer failure')

        with patch.object(ChatSpool, 'append_batch', append):
            _, task = self.start_worker(pages)
            try:
                await asyncio.wait_for(writing.wait(), 3)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(self.probe(self.demand))
                self.assertFalse(self.probe(self.main))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        self.assertTrue(self.probe(self.main))
        self.assertTrue(self.probe(self.demand))
        self.assertFalse(self.open_lock_fds())
