"""Qualify ownership with real Linux processes and small production media fixtures."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import copy_context
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src import html_cleanup, maintenance, resource_slot, video_fragments as video, video_range_parts as parts
from src.database import db_results
from src.twitch_api import video_hls as hls
import test_video_fragments as fixtures

COMPETE = """
import fcntl, os, sys
with os.fdopen(os.open(sys.argv[1], os.O_RDWR), 'rb') as file:
    try: fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: sys.exit(3)
"""
ACTOR = """
import asyncio, sys
from src import resource_slot, video_range_parts as parts
from pathlib import Path
import os, subprocess
resource_slot._slot = resource_slot.ResourceSlot(Path(sys.argv[1]), uid=os.getuid(), group=os.getgid(), protocol='v2')
program = sys.argv[2]
source = int(sys.argv[3])
async def main():
    async with resource_slot.section('fixture'):
        if program == 'nested':
            script = '''import subprocess, sys
fd = int(sys.argv[1])
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], pass_fds=(fd,))
print(child.pid, flush=True)
child.wait()
'''
            child = await parts._spawn(sys.executable, '-c', script, str(resource_slot.inherited_fd()))
            print(child.pid, flush=True)
        else:
            args = ['-v','error','-f','mpegts','-i','pipe:0']
            if program == 'ffmpeg': args += ['-f','null','-']
            child = await parts._spawn(program, *args, stdin=source, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            print(child.pid, flush=True)
        await child.wait()
asyncio.run(main())
"""


@unittest.skipUnless(sys.platform == 'linux', 'requires Linux flock and procfs')
class ResourceSlotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = parent / 'guard'
        self.root.mkdir(mode=0o750)
        self.path = self.root / 'resource.lock'
        self.path.touch(mode=0o660)
        self.root.chmod(0o750)
        self.path.chmod(0o660)
        self.demand = self.root / 'tcd-demand.lock'
        self.demand.touch()
        self.demand.chmod(0o660)
        self.slot = resource_slot.ResourceSlot(self.path, uid=os.getuid(), group=os.getgid(), cooldown=0)
        self.enterContext(patch.object(resource_slot, '_slot', self.slot))

    async def competitor(self, path=None):
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', COMPETE, str(path or self.path))
        return await asyncio.wait_for(child.wait(), 5)

    async def wait_free(self, path=None):
        for _ in range(40):
            if await self.competitor(path) == 0:
                return
            await asyncio.sleep(.05)
        self.fail('inode still held after the final worker terminated')

    async def test_two_processes_wait_under_the_same_inode_and_cancel(self):
        entered = asyncio.Event()

        async def waiter():
            async with resource_slot.section('queued', timeout=3):
                entered.set()

        fd_before = len(os.listdir('/proc/self/fd'))
        independent = copy_context()
        async with resource_slot.section('active'):
            fd = resource_slot.inherited_fd()
            self.assertEqual(self.path.stat().st_ino, os.fstat(fd).st_ino)
            self.assertFalse(os.get_inheritable(fd))
            self.assertEqual(3, await self.competitor())
            work = asyncio.create_task(waiter(), context=independent)
            await asyncio.sleep(.08)
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertFalse(entered.is_set())
            self.assertEqual(1, len(self.slot.waiters))
            with self.assertRaisesRegex(RuntimeError, 'Nested'):
                async with resource_slot.section('nested'):
                    self.fail('unexpected nested acquisition')
        self.assertEqual(0, await self.competitor())
        self.assertEqual(fd_before, len(os.listdir('/proc/self/fd')))

    async def test_wait_deadline_and_admission_close_during_active_phase(self):
        async with resource_slot.section('existing'):
            async def attempt(timeout):
                async with self.slot.hold('queued', timeout=timeout):
                    self.fail('unexpected grant')
            with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'wait_deadline'):
                await asyncio.create_task(attempt(.06))
            work = asyncio.create_task(attempt(3))
            await asyncio.sleep(.04)
            self.slot.close_admission()
            with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'admission_closed'):
                await asyncio.wait_for(work, .8)
            self.assertEqual(3, await self.competitor())
        self.assertEqual(0, await self.competitor())

    async def test_cooldown_gives_the_other_process_a_chance_between_sections(self):
        self.slot.cooldown = 1
        loop = asyncio.get_running_loop()
        async with resource_slot.section('first'):
            pass
        released = loop.time()
        self.assertEqual(0, await self.competitor())
        async with resource_slot.section('second', timeout=4):
            self.assertGreaterEqual(loop.time()-released, .99)
            self.assertEqual(3, await self.competitor())

    async def test_maintenance_cancels_a_pending_cleanup_contender(self):
        import fcntl

        app = SimpleNamespace(bot_data={}, running=True)
        self.slot.admit = lambda: not maintenance.admission_closed(app)
        operation = Mock()
        with self.path.open('r+b') as external:
            fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
            waiting = asyncio.create_task(resource_slot.blocking('fixture_cleanup', operation))
            await asyncio.sleep(.04)

            async def pause(_):
                failure, = await asyncio.gather(waiting, return_exceptions=True)
                self.assertIsInstance(failure, resource_slot.SlotUnavailable)

            coordinator = maintenance.Coordinator(app, pause, AsyncMock())
            owner = object()
            token = 'a'*32
            prepared = await asyncio.wait_for(coordinator.command('prepare', token, owner), 1)
            self.assertEqual('ready', prepared['status'])
            operation.assert_not_called()
            await coordinator.command('release', token, owner)
        self.assertEqual(0, await self.competitor())

    async def test_recheck_after_flock_refuses_stale_work_and_releases_inode(self):
        def check():
            if self.slot.owner is not None:
                raise resource_slot.SlotUnavailable('stale')

        with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'stale'):
            async with resource_slot.section('fixture', check=check):
                self.fail('stale phase started')
        self.assertEqual(0, await self.competitor())

    async def test_cleanup_and_recovery_take_a_section_per_object(self):
        import fcntl

        seen = []

        def protected(key, *_):
            with self.path.open('r+b') as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append(key)

        def attempts(_):
            yield 'one', None, None, True
            yield 'two', None, None, True

        with patch.object(html_cleanup, '_cleanup_steps', attempts), patch.object(html_cleanup, '_attempt', protected):
            await html_cleanup.cleanup_with_slot(threading.Event())
        with (patch.object(db_results, '_recovery_page', side_effect=[['three', 'four'], []]),
              patch.object(db_results, '_recovery_step', protected),
              patch.object(db_results, '_recover_orphan_leases')):
            await db_results.recover_with_slot()
        self.assertEqual(['one','two','three','four'], seen)
        self.assertFalse(self.slot.waiters)
        self.assertEqual(0, await self.competitor())

    async def test_inode_replacement_and_unsafe_entries_fail_closed(self):
        async with resource_slot.section('pin'):
            pass
        old = self.root/'previous'
        self.path.rename(old)
        self.path.touch()
        self.path.chmod(0o660)
        with self.assertRaisesRegex(resource_slot.SlotUnavailable, 'replaced_inode'):
            async with resource_slot.section('replaced'):
                self.fail('replacement accepted')
        self.path.unlink()
        self.path.symlink_to(old)
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.section('symlink'):
                pass
        self.path.unlink()
        os.mkfifo(self.path)
        self.path.chmod(0o660)
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.section('fifo'):
                pass
        self.path.unlink()
        old.rename(self.path)
        self.path.chmod(0o666)
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.section('mode'):
                pass
        self.path.chmod(0o660)
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.ResourceSlot(self.path, uid=os.getuid(), group=os.getgid()+1).hold('group'):
                pass
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.ResourceSlot(self.path, uid=os.getuid()+1, group=os.getgid()).hold('owner'):
                pass
        os.link(self.path, old)
        with self.assertRaises(resource_slot.SlotUnavailable):
            async with resource_slot.section('hardlink'):
                pass

    async def test_double_cancel_keeps_executor_ownership_and_closes_after_join(self):
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def work():
            loop.call_soon_threadsafe(entered.set)
            return release.wait(6)

        task = asyncio.create_task(resource_slot.blocking('thread', work))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            await asyncio.sleep(.02)
            task.cancel()
            self.assertFalse(task.done())
            self.assertEqual(3, await self.competitor())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        self.assertEqual(0, await self.competitor())

    async def test_failed_cancel_callback_still_drains_executor_before_release(self):
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def work():
            loop.call_soon_threadsafe(entered.set)
            release.wait(6)

        error = Mock(side_effect=RuntimeError('synthetic cleanup signal error'))
        task = asyncio.create_task(resource_slot.blocking('thread', work, on_cancel=error))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            await asyncio.sleep(.02)
            error.assert_called_once()
            self.assertEqual(3, await self.competitor())
        finally:
            release.set()
            with self.assertRaisesRegex(RuntimeError, 'synthetic cleanup signal error'):
                await asyncio.wait_for(task, 5)
        self.assertEqual(0, await self.competitor())

    async def test_double_cancel_spawn_keeps_ownership_while_spawn_is_pending(self):
        real_spawn = asyncio.create_subprocess_exec
        started = asyncio.Event()
        allow_spawn = asyncio.Event()
        spawned = []

        async def create(*args, **kwargs):
            if args[-1] != 'import time; time.sleep(30)':
                return await real_spawn(*args, **kwargs)
            started.set()
            await allow_spawn.wait()
            child = await real_spawn(*args, **kwargs)
            spawned.append(child)
            return child

        async def run():
            async with resource_slot.section('spawn'):
                await parts._spawn(sys.executable, '-c', 'import time; time.sleep(30)',
                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

        with patch.object(parts.asyncio, 'create_subprocess_exec', create):
            task = asyncio.create_task(run())
            try:
                await asyncio.wait_for(started.wait(), 3)
                task.cancel()
                await asyncio.sleep(.02)
                task.cancel()
                self.assertEqual(3, await self.competitor())
                self.assertFalse(task.done())
            finally:
                allow_spawn.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 8)
        self.assertEqual(1, len(spawned))
        self.assertIsNotNone(spawned[0].returncode)
        self.assertEqual(0, await self.competitor())

    async def test_terminate_drains_pipes_kills_and_reaps_before_release(self):
        code = r"""import os, signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write(1, b'armed\n')
while True:
    os.write(1, b'x' * 65536)
    os.write(2, b'y' * 65536)
"""
        armed = asyncio.Event()
        children = []

        async def supervise():
            async with resource_slot.section('fixture'):
                proc = await parts._spawn(sys.executable, '-c', code,
                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                children.append(proc)
                try:
                    self.assertEqual(b'armed\n', await proc.stdout.readline())
                    armed.set()
                    await proc.wait()
                finally:
                    await parts.finish(parts._finish_media(proc))

        task = asyncio.create_task(supervise())
        try:
            await asyncio.wait_for(armed.wait(), 4)
            task.cancel()
            await asyncio.sleep(.05)
            task.cancel()
            self.assertEqual(3, await self.competitor())
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 8)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(-signal.SIGKILL, children[0].returncode)
        self.assertEqual(0, await self.competitor())

    async def death(self, program):
        read, write = os.pipe()
        parent = None
        descendants = []
        try:
            parent = await asyncio.create_subprocess_exec(sys.executable, '-c', ACTOR, str(self.path), program, str(read),
                                                          pass_fds=(read,), stdout=asyncio.subprocess.PIPE)
            line = await asyncio.wait_for(parent.stdout.readline(), 6)
            descendants.append(int(line))
            if program == 'nested':
                # The wrapper and its child can report in either order.
                descendants.append(int(await asyncio.wait_for(parent.stdout.readline(), 6)))
                ppid = {pid: int(next(row for row in Path(f'/proc/{pid}/status').read_text().splitlines()
                                     if row.startswith('PPid:')).split()[1]) for pid in descendants}
                wrapper = next(pid for pid, owner in ppid.items() if owner == parent.pid)
                survivor = next(pid for pid in descendants if pid != wrapper)
            else:
                wrapper, survivor = None, descendants[0]
                self.assertEqual(program, os.readlink(f'/proc/{survivor}/exe').rsplit('/', 1)[-1])
            fd_dir = Path(f'/proc/{survivor}/fd')
            locked_file = self.path.stat()
            descriptors = []
            for entry in fd_dir.iterdir():
                try:
                    descriptors.append(entry.stat())
                except FileNotFoundError:
                    # The media process can close unrelated descriptors during startup.
                    continue
            self.assertTrue(any(st.st_ino == locked_file.st_ino and st.st_dev == locked_file.st_dev
                                for st in descriptors))
            demand_file = self.demand.stat()
            self.assertFalse(any((st.st_dev, st.st_ino) == (demand_file.st_dev, demand_file.st_ino)
                                 for st in descriptors))
            self.assertEqual(3, await self.competitor(self.demand))
            os.kill(parent.pid, signal.SIGKILL)
            if wrapper is not None:
                os.kill(wrapper, signal.SIGKILL)
            await self.wait_free(self.demand)
            self.assertEqual(3, await self.competitor())
            os.kill(survivor, signal.SIGKILL)
            self.assertEqual(-signal.SIGKILL, await asyncio.wait_for(parent.wait(), 5))
            await self.wait_free()
        finally:
            os.close(read)
            os.close(write)
            for pid in descendants:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if parent is not None and parent.returncode is None:
                parent.kill()
                await parent.wait()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
    async def test_ffmpeg_and_ffprobe_retain_the_flock_after_parent_sigkill(self):
        for program in ('ffmpeg', 'ffprobe'):
            with self.subTest(program=program):
                await self.death(program)

    async def test_grandchild_retains_the_flock_when_both_ancestors_die(self):
        await self.death('nested')

    async def test_unrelated_exec_does_not_inherit_fd(self):
        async with resource_slot.section('active'):
            fd = resource_slot.inherited_fd()
            code = "import os, sys; assert not os.path.exists('/proc/self/fd/'+sys.argv[1])"
            child = await asyncio.create_subprocess_exec(sys.executable, '-c', code, str(fd))
            self.assertEqual(0, await child.wait())

    async def test_media_spawn_inherits_spool_and_resource_descriptors(self):
        spool = self.root/'spool'
        spool.touch()
        with spool.open('rb') as lease:
            async with resource_slot.section('active'):
                fd = resource_slot.inherited_fd()
                code = ("import os, sys; first, second = map(int, sys.argv[1:]); "
                        "assert os.fstat(first).st_ino != os.fstat(second).st_ino")
                child = await parts._spawn(sys.executable, '-c', code, str(fd), str(lease.fileno()),
                                           lease=lease.fileno())
                self.assertEqual(0, await child.wait())

    ffmpeg = staticmethod(fixtures.MediaTests.ffmpeg)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
    async def test_ready_lookahead_batches_without_holding_slot_for_progress(self):
        fixture = self.root/'ready-source'
        fixture.mkdir()
        index = await fixtures.MediaTests.build_fixture(self, fixture, 'mpegts')
        work = self.root/'ready-part'
        work.mkdir()
        original = parts._media_phase
        phases, positions = [], []

        @asynccontextmanager
        async def record(phase, guard):
            phases.append(phase)
            async with original(phase, guard):
                yield

        async def fetch(_, url, limit, *, target):
            return target.write((fixture/url.rsplit('/', 1)[-1]).read_bytes())

        async def progress(position):
            self.assertIsNone(resource_slot.inherited_fd())
            positions.append(position)

        with patch.object(parts, '_media_phase', record), patch.object(hls, '_fetch', fetch):
            part = await asyncio.wait_for(parts.build(
                None, index, 0, work, work/'part.mp4', None, None, Mock(), progress, stop=2), 15)
        self.assertEqual(2, part.next_cursor)
        self.assertEqual([1, 2], positions)
        self.assertEqual(1, phases.count('source_probe_and_scan'))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
    async def test_real_video_pipeline_releases_during_network_and_partial_disk_gate(self):
        self.slot = resource_slot.ResourceSlot(self.path, uid=os.getuid(), group=os.getgid(), protocol='v2')
        self.enterContext(patch.object(resource_slot, '_slot', self.slot))
        fixture = self.root/'source'
        fixture.mkdir()
        index = await fixtures.MediaTests.build_fixture(self, fixture, 'mpegts')
        work = self.root/'part'
        work.mkdir()
        first = (fixture/'clip00.ts').read_bytes()
        gate = video.SegmentGate(hls.MAX_SEGMENT_BYTES + len(first) - 1)
        gate.report = AsyncMock()
        requested, answer = asyncio.Event(), asyncio.Event()
        fetches = []

        async def fetch(_, url, limit, *, target):
            name = url.rsplit('/', 1)[-1]
            fetches.append(name)
            if name == 'clip00.ts':
                requested.set()
                await answer.wait()
            return target.write((fixture/name).read_bytes())

        with patch.object(hls, '_fetch', fetch):
            task = asyncio.create_task(parts.build(None, index, 0, work, work/'part.mp4', None, None,
                                                   Mock(), AsyncMock(), stop=2, gate=gate))
            try:
                await asyncio.wait_for(requested.wait(), 3)
                self.assertEqual(0, await self.competitor())
                self.assertEqual(0, await self.competitor(self.demand))
                answer.set()
                await asyncio.wait_for(gate.parked.wait(), 5)
                self.assertEqual(['clip00.ts'], fetches)
                self.assertEqual(0, await self.competitor())
                self.assertEqual(0, await self.competitor(self.demand))
                gate.released.set()
                part = await asyncio.wait_for(asyncio.shield(task), 15)
                self.assertEqual(2, part.next_cursor)
                self.assertEqual(['clip00.ts','clip01.ts'], fetches)
                self.assertEqual(0, await self.competitor())
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
