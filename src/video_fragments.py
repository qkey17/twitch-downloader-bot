"""Owner-only ordered video delivery using a single media slot."""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile

import aiohttp
from telegram import InputFile
from telegram.error import TelegramError

from src import config, video_range_index as timeline, video_range_parts as parts
from src.file_lock import try_lock_file
from src.maintenance import admission_closed
from src.twitch_api import video_hls as hls
from src.video_range_state import State
from src.video_timing import PartTiming, count, measure, measure_send, profile_part, timed
from src.workers.worker_io import run_blocking
from src.vod_start_guard import start_guard

KEY = 'tdb_video_fragments'
GIB = 1024**3
MIB = 1024**2
RESERVE = 12 * GIB
WORK = 7 * GIB
_LOCAL_API_ROOT = Path('/var/lib/tdb-bot-api')
# Next part at worst, including a candidate, an uncommitted segment/map
# and the same half-GiB headroom used by the existing runtime guard.
_OVERLAP_WORK = (parts.WINDOW + hls.MAX_VIDEO_BYTES + parts.DISK_EXCESS
                 + hls.MAX_SEGMENT_BYTES + 2 * parts.MAX_INIT + 512 * MIB)
SENT = 'Видео отправлено.'
CANCELLED = 'Подготовка видео отменена.'
UNKNOWN = 'Не удалось подтвердить отправку. Проверьте чат и откройте /video.'
PAUSED = 'Загрузка видео приостановлена. Продолжить можно через /video.'
_SEND_TIMEOUT = 2160
_DISK_TOLERANCE = 256 * MIB
_SETTLE_TIMEOUT = 90
_SETTLE_INTERVAL = 3
_UPLOAD_FENCE = ('Не подтверждено завершение прежнего экземпляра Local Bot API. '
                 'Сверьте чат и проверьте состояние задачи через /video.')
_DISK_PAUSE = ('Свободное место снизилось. Нельзя отличить задержку очистки Local Bot API '
               'от расхода диска другими службами. Продолжите после освобождения места.')
_SPOOL_FILE = re.compile(r'(?:fragment-[a-z0-9_]{8}\.mp4|\.video-checkpoint-[a-z0-9_]{8})')
_SPOOL_DIRECTORY = re.compile(r'range-work-[a-z0-9_]{8}')
log = logging.getLogger(__name__)


def available(app, owner, chat):
    return (type(owner) is int and owner == chat and config.get_admin_user_id() == owner
            and getattr(getattr(app, 'bot', None), 'local_mode', False) is True
            and service(app) is not None)


def service(app):
    return getattr(app, 'bot_data', {}).get(KEY)


def setup(app):
    value = os.getenv('TCD_VIDEO_SPOOL_DIR')
    if not value or not app.bot.local_mode:
        return
    root = Path(value)
    try:
        protected = [config.PROJECT_ROOT, Path.home() / 'tdb-backups',
                     Path.home() / 'tdb-offsite', config.PUBLIC_HTML_DIR, config.SPOOL_DIR, config.OUT_DIR]
        if (not root.is_absolute() or root.resolve() != root or root == Path.home()
                or any(root.is_relative_to(p) or p.is_relative_to(root)
                       for p in (Path(v).resolve() for v in protected if v))):
            raise OSError
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise OSError
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            raise OSError
        manager = VideoJobs(app, root)
        with manager.spool():
            manager.state.read()
    except (OSError, AttributeError, ValueError, hls.VideoError):
        log.warning('Video unavailable: check private spool, checkpoint and FFmpeg')
    else:
        app.bot_data[KEY] = manager


async def stop(app):
    manager = service(app)
    if manager is not None:
        await manager.close()


def check_space(root, expected=0):
    if shutil.disk_usage(root).free < RESERVE + expected:
        raise hls.VideoError('Недостаточно свободного места для видео.')


def _disk_paths(root):
    api = _LOCAL_API_ROOT
    if not api.is_dir():
        return (root,)
    # The Local API owns one extra multipart copy. Never remove its files.
    return (root,) if root.stat().st_dev == api.stat().st_dev else (root, api)


def _linux_value(path, key):
    try:
        for line in path.read_text().splitlines():
            if line.startswith(key + ' '):
                return int(line.split()[1])
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        pass
    return None


def _anon_path():
    try:
        groups = Path('/proc/self/cgroup').read_text().splitlines()
    except FileNotFoundError:
        return None
    group = next((line[3:] for line in groups if line.startswith('0::')), None)
    return Path('/sys/fs/cgroup') / group.lstrip('/') / 'memory.stat' if group is not None else None


def _local_api_invocation():
    # Fixed read-only query to the existing loopback service. If systemd is
    # unavailable, normal downloads still work and unresolved sends stay fenced.
    try:
        response = subprocess.check_output(
            ['/usr/bin/systemctl', 'show', '--property=ActiveState,InvocationID',
             '--', 'tdb-local-bot-api.service'], stderr=subprocess.DEVNULL, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    values = dict(line.split('=', 1) for line in response.splitlines() if '=' in line)
    invocation = values.get('InvocationID', '')
    if (values.get('ActiveState') == 'active' and invocation != '0' * 32
            and re.fullmatch(r'[0-9a-f]{32}', invocation)):
        return invocation
    return None


class Budget:
    def __init__(self, root, credit=0):
        self.disks = _disk_paths(root)
        self.free = [shutil.disk_usage(path).free for path in self.disks]
        self.free[0] += credit
        self.anon_path = _anon_path()
        self.baseline = _linux_value(self.anon_path, 'anon') if self.anon_path else None
        self.check_start(credit)

    def check_start(self, credit=0):
        for i, path in enumerate(self.disks):
            needed = WORK if len(self.disks) == 1 else (5 * GIB if i == 0 else 2 * GIB)
            check_space(path, needed - (0 if i else credit))
        self.memory(300)

    def can_overlap(self, outgoing):
        # Require a known shared filesystem. Count the file being sent, a
        # multipart copy and a separate TDLib copy even when the latter is absent.
        if not self.shared() or 3 * outgoing + _OVERLAP_WORK > WORK:
            return False
        try:
            check_space(self.disks[0], 2 * outgoing + _OVERLAP_WORK)
            self.memory(350)
        except hls.VideoError:
            return False
        return True

    def shared(self):
        return len(self.disks) == 1 and _LOCAL_API_ROOT.is_dir() and self.baseline is not None

    def partial_window(self, outgoing):
        if not self.shared():
            return 0
        try:
            self.memory(350)
        except hls.VideoError:
            return 0
        copies = 2 * outgoing + 512 * MIB
        limit = min(WORK - outgoing - copies,
                    shutil.disk_usage(self.disks[0]).free - RESERVE - copies,
                    parts.WINDOW)
        return limit if limit >= hls.MAX_SEGMENT_BYTES + parts.MAX_INIT else 0

    def overlap_guard(self, outgoing, pid=None):
        self.guard(pid)
        # Conservatively leave room for both upload copies even if one
        # already exists. Resource pressure aborts only speculative work.
        check_space(self.disks[0], 2 * outgoing + 512 * MIB)
        self.memory(300)

    def memory(self, minimum):
        free = _linux_value(Path('/proc/meminfo'), 'MemAvailable:')
        if free is not None and free * 1024 < minimum * MIB:
            raise hls.VideoError('Недостаточно доступной памяти. Продолжите позже через /video.')
        anon = _linux_value(self.anon_path, 'anon') if self.anon_path else None
        if anon is not None and self.baseline is not None and anon - self.baseline > 160 * MIB:
            raise hls.VideoError('Подготовка видео достигла бюджета памяти. Продолжите позже через /video.')

    def guard(self, pid=None):
        for path in self.disks:
            check_space(path, 512 * MIB)
        self.memory(180)
        if pid:
            rss = _linux_value(Path(f'/proc/{pid}/status'), 'VmRSS:')
            if rss is not None and rss * 1024 > 128 * MIB:
                raise hls.VideoError('FFmpeg достиг бюджета памяти. Продолжите позже через /video.')

    def before_send(self, size):
        check_space(self.disks[-1], size + 512 * MIB)
        self.memory(220)

    def checkpoint(self):
        return {'paths': [str(path) for path in self.disks], 'free': self.free}

    def expected(self, baseline, recent=None):
        if (not baseline or baseline['paths'] != [str(path) for path in self.disks]
                or len(baseline['free']) != len(self.disks)
                or (recent is not None and len(recent) != len(self.disks))):
            raise hls.VideoError('Не удалось сопоставить исходный дисковый бюджет видео.')
        return ([max(initial, before) for initial, before in zip(baseline['free'], recent)]
                if recent is not None else baseline['free'])

    def released(self, expected, credit=0):
        return all(shutil.disk_usage(path).free + (0 if i else credit) >= free - _DISK_TOLERANCE
                   for i, (path, free) in enumerate(zip(self.disks, expected)))

    def check_released(self, expected, credit=0):
        if not self.released(expected, credit):
            raise hls.VideoError(_DISK_PAUSE)
        self.check_start(credit)

    @timed('disk_settle')
    async def settle(self, expected, credit=0):
        try:
            async with asyncio.timeout(_SETTLE_TIMEOUT):
                while not self.released(expected, credit):
                    await asyncio.sleep(_SETTLE_INTERVAL)
                self.check_start(credit)
        except TimeoutError:
            raise hls.VideoError(_DISK_PAUSE) from None


def filename(operation, part_number):
    return f'TCD-{operation["id"]}-{part_number}.mp4'


def pending_part_number(operation):
    delivered = len(operation['confirmed'])
    sending = operation['sending']
    if delivered or sending and sending['next'] < operation['total']:
        return delivered + 1
    return None


def _rendition(quality):
    return [quality.label, quality.bandwidth, quality.fps]


def _note(message, operation):
    sent = operation['confirmed']
    if sent:
        left, right = hls.clock(Decimal(sent[0]['start'])), hls.clock(Decimal(sent[-1]['end']))
        message += f'\nДоставлено: {left} – {right}. Частей: {len(sent)}.'
    return message


def allocated_file(path):
    info = path.lstat()
    return min(info.st_size, getattr(info, 'st_blocks', 0) * 512) if stat.S_ISREG(info.st_mode) else 0


def allocated_inputs(root):
    return sum(allocated_file(path) for path in root.iterdir())


class SegmentGate:
    """A partial builder may wait only between completed local file operations."""

    def __init__(self, limit):
        self.limit = limit
        self.parked = asyncio.Event()
        self.released = asyncio.Event()
        self.freeze = False
        self.report = None

    def allows(self, needed):
        return self.released.is_set() or (not self.freeze and needed is not None and needed <= self.limit)

    async def before(self, needed, deadline=None):
        if self.allows(needed):
            return
        if deadline is not None:
            remaining = max(0, deadline.when() - asyncio.get_running_loop().time())
            deadline.reschedule(None)
        self.parked.set()
        try:
            await self.report('hold', None)
            await self.released.wait()
        finally:
            if deadline is not None:
                deadline.reschedule(asyncio.get_running_loop().time() + remaining)

    async def wait_for_stable_files(self, task):
        self.freeze = True
        if task.done():
            return False
        boundary = asyncio.create_task(self.parked.wait())
        try:
            await asyncio.wait({task, boundary}, return_when=asyncio.FIRST_COMPLETED)
            return self.parked.is_set() and not task.done()
        finally:
            boundary.cancel()
            await asyncio.gather(boundary, return_exceptions=True)


@dataclass
class Prepared:
    work: Path
    part: parts.Part
    timing: PartTiming

    @property
    def output(self):
        return self.work / 'part.mp4'

    def allocated(self):
        # Only stable files exclusively owned by us are credited. Never
        # credit logical/sparse size, uploads, or an active builder.
        return allocated_file(self.output)


class VideoJobs:
    def __init__(self, app, root):
        self.app = app
        self.root = root
        self.state = State(root)
        self.task = None
        self.sending = False
        self.closing = False
        self.pause_requested = False
        self.prefetch = None

    @property
    def active(self):
        return self.task is not None and not self.task.done()

    @contextmanager
    def spool(self, clean=True):
        path = self.root / '.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'r+b') as lock:
            info = os.fstat(fd)
            uid = self.root.stat().st_uid
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
                raise OSError('Unsafe video spool lock')
            if not try_lock_file(lock):
                raise hls.VideoError('Подготовка видео уже выполняется.')
            if clean:
                for path in self.root.iterdir():
                    if _SPOOL_FILE.fullmatch(path.name):
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
                            raise OSError('Unsafe video artifact in spool')
                        path.unlink()
                    elif _SPOOL_DIRECTORY.fullmatch(path.name):
                        info = path.lstat()
                        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
                            raise OSError('Unsafe video directory')
                        shutil.rmtree(path)
            yield fd

    def admission(self, owner, chat):
        if not self.allowed(owner, chat):
            raise hls.VideoError('Подготовка видео временно недоступна.')
        if self.active:
            raise hls.VideoError('Дождитесь завершения текущей видеозадачи.')
        with start_guard(check_resources=False) as allowed:
            if not allowed:
                raise hls.VideoError('Сейчас проводится обслуживание. Повторите запрос позже.')

    def allowed(self, owner, chat):
        return (available(self.app, owner, chat) and not self.closing and self.app.running
                and not admission_closed(self.app))

    def start(self, owner, chat, interval, quality, progress, *, vod, duration, card='',
              caption=None, reply_markup=None):
        self.admission(owner, chat)
        if not 0 <= interval[0] < interval[1] <= duration:
            raise hls.VideoError('Недопустимый интервал.')
        with self.spool(clean=False):
            if self.state.read() is not None:
                raise hls.VideoError('Видеослот занят сохранённой задачей. Откройте /video.')
            disk_budget = Budget(self.root).checkpoint()
            operation = dict(version=1, id=secrets.token_hex(16), owner=owner, chat=chat, vod=vod,
                             duration=duration, interval=list(interval), quality=_rendition(quality),
                             card=card, anchor=None, total=None, cursor=0, confirmed=[], sending=None,
                             disk_budget=disk_budget, settle_free=None)
            self.state.save(operation)
        return self.launch(operation, progress, caption, reply_markup)

    def resume(self, owner, chat, operation_id, progress, caption, reply_markup, *, retry=False):
        self.admission(owner, chat)
        Budget(self.root)
        with self.spool(clean=False):
            op = self.current(owner, chat, operation_id)
            if op.get('closed'):
                raise hls.VideoError('Задача закрыта. Освободите видеослот через /video.')
            if bool(op['sending']) != retry:
                raise hls.VideoError('Сначала уточните результат отправки через /video.')
        return self.launch(op, progress, caption, reply_markup, retry=retry)

    def current(self, owner, chat, operation_id=None):
        if not available(self.app, owner, chat):
            raise hls.VideoError('Действие недоступно.')
        op = self.state.read()
        if not op or (op['owner'], op['chat']) != (owner, chat) or (operation_id and op['id'] != operation_id):
            raise hls.VideoError('Видеозадача уже завершена или недоступна.')
        return op

    def abandon(self, owner, chat, operation_id):
        if self.active:
            raise hls.VideoError('Сначала приостановите текущую задачу.')
        with self.spool(clean=False):
            operation = self.current(owner, chat, operation_id)
            if operation['sending'] or operation['settle_free'] is not None:
                operation['closed'] = True
                self.state.save(operation)
                return _note('Задача закрыта. Видеослот защищён до проверки отправки и диска. Откройте /video.',
                             operation)
            self.state.save(None)
        return _note('Видеозадача закрыта. Отправленные файлы остались в чате.', operation)

    async def release(self, owner, chat, operation_id):
        if self.active:
            raise hls.VideoError('Видеозадача ещё выполняется.')
        with self.spool():
            op = self.current(owner, chat, operation_id)
            if not op.get('closed'):
                raise hls.VideoError('Задача не закрыта.')
            budget = Budget(self.root)
            if op['sending']:
                await self.check_upload_release(op, budget)
            else:
                budget.check_released(budget.expected(op.get('disk_budget'), op['settle_free']))
            self.state.save(None)
        return _note('Видеослот освобождён. Ранее принятые Telegram файлы могут появиться позже.', op)

    def confirm(self, owner, chat, message):
        if self.active:
            raise hls.VideoError('Видеозадача ещё выполняется.')
        with self.spool(clean=False):
            operation = self.current(owner, chat)
            delivery = operation['sending']
            video = getattr(message, 'video', None)
            if (not delivery or video is None or getattr(message.from_user, 'id', None) != self.app.bot.id
                    or message.chat_id != chat or video.file_name != filename(operation, delivery['number'])
                    or video.file_size != delivery['size']):
                raise hls.VideoError('Ответьте /video на видео именно этой неподтверждённой части.')
            subject = 'Видео подтверждено.' if pending_part_number(operation) is None else 'Часть подтверждена.'
            self.commit(operation, message)
        if operation.get('closed'):
            return f'{subject} Откройте /video, чтобы освободить видеослот.'
        if delivery['next'] == operation['total']:
            return f'{subject} Откройте /video, чтобы завершить задачу.'
        return f'{subject} Откройте /video для продолжения.'

    def launch(self, op, progress, caption, reply_markup, *, retry=False):
        self.pause_requested = False
        self.task = asyncio.create_task(self._run(op, progress, caption, reply_markup, retry=retry),
                                        name='tdb-video-range')
        return self.task

    def pause_after_part(self):
        self.pause_requested = True
        if self.prefetch is not None:
            self.prefetch.cancel()

    def cancel(self, task):
        if not self.active or task is not self.task or task.cancelling():
            return False
        if self.sending:
            if self.prefetch is None:
                return False
            self.pause_after_part()
            return True
        return task.cancel()

    async def close(self):
        self.closing = True
        if self.active:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def commit(self, op, message):
        sent = op['sending']
        video = getattr(message, 'video', None)
        if (video is None or video.file_size != sent['size'] or not isinstance(video.file_id, str)
                or not 0 < len(video.file_id) <= 256 or type(message.message_id) is not int
                or message.chat_id != op['chat']):
            raise hls.VideoError(UNKNOWN)
        committed = {key: value for key, value in sent.items() if key not in ('disk_free', 'nonce', 'fence_invocation')}
        committed.update(message_id=message.message_id, file_id=video.file_id)
        updated = dict(op, confirmed=[*op['confirmed'], committed], cursor=sent['next'], sending=None,
                       settle_free=sent['disk_free'])
        self.state.save(updated)
        op.update(updated)

    async def index(self, session, op, path):
        async with asyncio.timeout(130):
            duration, qualities = await hls.qualities(session, op['vod'])
            matches = [quality for quality in qualities if _rendition(quality) == op['quality']]
            if duration != op['duration'] or len(matches) != 1:
                raise hls.VideoError('Выбранная дорожка или длительность VOD изменилась.')
            quality = matches[0]
            with path.open('w+b') as file:
                await hls._fetch(session, quality.url, timeline.MAX_MANIFEST, target=file)
                file.seek(0)
                task = asyncio.create_task(asyncio.to_thread(timeline.parse, file, quality.url,
                                                              *op['interval'], duration))
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.gather(task, return_exceptions=True)
                    raise

    @timed('hls_manifest_index')
    async def checked_index(self, session, op, work):
        playlist = work/'playlist'
        index = await self.index(session, op, playlist)
        playlist.unlink(missing_ok=True)
        cursor = op['cursor']
        if (op['anchor'] is not None and (op['anchor'] != index.anchor or op['total'] != len(index))
                or not 0 <= cursor <= len(index)):
            raise hls.VideoError('Плейлист Twitch изменился. Продолжение небезопасно.')
        if cursor:
            last = op['confirmed'][-1]
            boundary = index[cursor-1].end
            if (last['next'] != cursor or Decimal(last['end']) != Decimal(boundary) / timeline.SECOND
                    or (cursor < len(index) and index[cursor].start != boundary)):
                raise hls.VideoError('Границы продолжения Twitch изменились. Продолжение небезопасно.')
        if op['anchor'] is None:
            op.update(anchor=index.anchor, total=len(index))
            self.state.save(op)
        return index

    async def observe_upload(self, op):
        # Observe after the HTTP client has unwound. An invocation sampled
        # before sending could be replaced just before the upload reaches it.
        invocation = await asyncio.to_thread(_local_api_invocation)
        if invocation:
            saved = self.state.read()
            if saved and saved['id'] == op['id'] and saved['sending'] == op['sending']:
                marker = dict(saved['sending'], fence_invocation=invocation)
                self.state.save(dict(saved, sending=marker))
                op['sending'] = marker

    async def check_upload_release(self, op, budget):
        pending = op['sending']
        observed = pending.get('fence_invocation')
        invocation = await asyncio.to_thread(_local_api_invocation)
        if observed is None and invocation:
            # A crash can prevent the post-request observation. Pin the
            # current invocation before permitting any possible successor.
            marker = dict(pending, fence_invocation=invocation)
            self.state.save(dict(op, sending=marker))
            op['sending'] = marker
        if not observed or not invocation or invocation == observed:
            raise hls.VideoError(_UPLOAD_FENCE)
        budget.check_released(budget.expected(op.get('disk_budget'), pending['disk_free']))

    async def deliver(self, op, part, output, progress, caption, reply_markup, budget, overlap):
        number = len(op['confirmed']) + 1
        part_number = number if number > 1 or part.next_cursor < op['total'] else None
        await progress('send', None, part_number)
        # An awaited Telegram edit can give maintenance a chance to close admission.
        if self.pause_requested or not self.allowed(op['owner'], op['chat']):
            return False
        with start_guard(check_resources=False) as allowed:
            if not allowed:
                return False
        budget.before_send(part.size)
        op['sending'] = dict(number=number, nonce=secrets.token_hex(6), start=str(part.start), end=str(part.end), size=part.size,
                             sha256=part.digest, next=part.next_cursor, disk_free=budget.free)
        self.state.save(op)
        self.sending = True
        try:
            overlap(number)
            async with asyncio.timeout(_SEND_TIMEOUT):
                with measure_send(), output.open('rb') as stream:
                    message = await self.app.bot.send_video(
                        chat_id=op['chat'], video=InputFile(stream, filename=filename(op, number), read_file_handle=False),
                        supports_streaming=True, width=part.width, height=part.height,
                        duration=round(part.end - part.start), caption=caption(part.start, part.end, part_number)
                        if caption else None, parse_mode='HTML', reply_markup=reply_markup,
                        connect_timeout=5, pool_timeout=5, write_timeout=360, read_timeout=1800)
            self.commit(op, message)
        except (Exception, asyncio.CancelledError):
            if self.prefetch is not None:
                self.prefetch.cancel()
            try:
                await self.observe_upload(op)
            except OSError:
                # The pre-send checkpoint is already durable. A later owner
                # action will pin an invocation if no observation was saved.
                pass
            raise
        self.sending = False
        return True

    @staticmethod
    def percent(index, cursor):
        begin, end = index[0].start, index[len(index)-1].end
        point = index[cursor-1].end if cursor else begin
        return min(99, int((point-begin) * 100 / (end-begin)))

    def verify_checkpoint(self, op):
        saved = self.state.read()
        if (saved is None or saved['id'] != op['id'] or saved['cursor'] != op['cursor']
                or saved['sending'] != op['sending'] or saved.get('closed')):
            raise hls.VideoError('Контрольная запись изменилась. Проверьте /video.')

    async def settle(self, op, budget, credit=0):
        expected = budget.expected(op.get('disk_budget'), op['settle_free'])
        if op['settle_free'] is not None:
            await budget.settle(expected, credit)
            op['settle_free'] = None
            self.state.save(op)
        else:
            budget.check_released(expected, credit)

    async def prepare(self, session, index, cursor, ratio, lease, work, guard, progress, stop=None, gate=None):
        output = work / 'part.mp4'
        await progress('prepare', self.percent(index, cursor))

        async def collecting(end):
            await progress('prepare', self.percent(index, end))

        async def phase(stage):
            await progress(stage, None)

        part = await parts.build(session, index, cursor, work, output, ratio, lease,
                                 guard, collecting, stop=stop, phase=phase, gate=gate)
        # Nothing but the verified MP4 is needed after this point, even if
        # sending fails. A retry reconstructs it from the durable checkpoint.
        await run_blocking(self.remove_inputs, work, output)
        count('mp4_bytes', part.size)
        count('mp4_duration_ms', part.duration * 1000)
        return part

    @staticmethod
    def remove_inputs(work, keep=None):
        for path in work.iterdir():
            if path != keep:
                path.unlink()

    async def prepare_next(self, session, index, outgoing, lease, budget, progress, number, work, gate):
        timing = PartTiming()
        with timing.capture():
            count('pipeline_prefetched')

            async def report(stage, percent):
                await progress(stage, percent, number + 1, next_part=True)

            if gate is not None:
                gate.report = report

            def guard(pid=None):
                if gate is not None and gate.released.is_set():
                    budget.guard(pid)
                else:
                    budget.overlap_guard(outgoing.size, pid)

            guard()
            part = await self.prepare(session, index, outgoing.next_cursor, outgoing.ratio,
                                      lease, work, guard, report, gate=gate)
            if part.start != outgoing.end:
                raise hls.VideoError('Границы продолжения Twitch изменились. Продолжение небезопасно.')
            await report('ready', None)
            return Prepared(work, part, timing)

    async def take_prefetch(self):
        try:
            return await asyncio.shield(self.prefetch)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except (hls.VideoError, aiohttp.ClientError, OSError, TimeoutError):
            count('pipeline_fallback')
        self.prefetch = None
        return None

    async def _run(self, op, progress, caption, reply_markup, *, retry=False):
        index = cached = work = next_work = None
        ratio = None
        can_refresh = True
        try:
            with self.spool() as lease:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                    try:
                        while op['total'] is None or op['cursor'] < op['total']:
                            if self.pause_requested or not self.allowed(op['owner'], op['chat']):
                                return _note('Видеозадача приостановлена. Продолжить можно через /video.', op)
                            with start_guard(check_resources=False) as allowed:
                                if not allowed:
                                    return _note(PAUSED, op)
                            self.verify_checkpoint(op)
                            work = cached.work if cached else Path(tempfile.mkdtemp(prefix='range-work-', dir=self.root))
                            credit = cached.allocated() if cached else 0
                            with profile_part(len(op['confirmed']) + 1, cached.timing if cached else None):
                                budget = Budget(self.root, credit)
                                await self.settle(op, budget, credit)
                                pending = op['sending'] if retry else None
                                if pending:
                                    await self.check_upload_release(op, budget)
                                if cached:
                                    part = cached.part
                                else:
                                    part_number = pending_part_number(op)

                                    async def report(stage, percent):
                                        await progress(stage, percent, part_number)

                                    if index is None:
                                        await report('prepare', 0)
                                        index = await self.checked_index(session, op, work)
                                    stop = pending['next'] if pending else None
                                    if pending and not op['cursor'] < stop <= len(index):
                                        raise hls.VideoError('Границы прежней части больше недоступны.')
                                    try:
                                        part = await self.prepare(session, index, op['cursor'], ratio, lease,
                                                                  work, budget.guard, report, stop)
                                    except hls.CDNAccessError:
                                        if not can_refresh:
                                            raise
                                        can_refresh = False
                                        await run_blocking(self.remove_inputs, work)
                                        index = None
                                        index = await self.checked_index(session, op, work)
                                        part = await self.prepare(session, index, op['cursor'], ratio, lease,
                                                                  work, budget.guard, report, stop)
                                if pending and (part.next_cursor != pending['next'] or part.start != Decimal(pending['start'])
                                                or part.end != Decimal(pending['end']) or part.size != pending['size']
                                                or part.digest != pending['sha256']):
                                    raise hls.VideoError('Не удалось воспроизвести прежнюю часть без изменений.')
                                cached = None
                                ratio = part.ratio

                                gate = None

                                def overlap(number):
                                    nonlocal next_work, gate
                                    if part.next_cursor >= len(index):
                                        return
                                    if not budget.can_overlap(part.size):
                                        window = budget.partial_window(part.size)
                                        if not window:
                                            return
                                        gate = SegmentGate(window)
                                    try:
                                        next_work = Path(tempfile.mkdtemp(prefix='range-work-', dir=self.root))
                                    except OSError:
                                        return
                                    self.prefetch = asyncio.create_task(
                                        self.prepare_next(session, index, part, lease, budget, progress, number, next_work, gate),
                                        name='tdb-video-prefetch')

                                if not await self.deliver(op, part, work/'part.mp4', progress, caption,
                                                          reply_markup, budget, overlap):
                                    return _note(PAUSED, op)
                                retry = False
                                await run_blocking(shutil.rmtree, work)
                                work = None
                                if self.prefetch is not None:
                                    if not self.pause_requested:
                                        await progress('promote', None, len(op['confirmed']) + 1)
                                    if gate is not None and await gate.wait_for_stable_files(self.prefetch):
                                        # The builder cannot write or remove files until released.
                                        credit = await run_blocking(allocated_inputs, next_work)
                                        await self.settle(op, budget, credit)
                                        gate.released.set()
                                    cached = await self.take_prefetch()
                                    self.prefetch = None
                                    if self.pause_requested:
                                        cached = None
                                    if not cached:
                                        await run_blocking(shutil.rmtree, next_work)
                                        next_work = None
                                await self.settle(op, budget, cached.allocated() if cached else 0)
                                if cached:
                                    work, next_work = next_work, None
                            # Let maintenance take over at every confirmed boundary.
                            await asyncio.sleep(.25)
                        self.verify_checkpoint(op)
                        if op['settle_free'] is not None:
                            await self.settle(op, Budget(self.root))
                        self.state.save(None)
                    finally:
                        if self.prefetch is not None:
                            self.prefetch.cancel()
                            drained = asyncio.gather(self.prefetch, return_exceptions=True)
                            while not drained.done():
                                try:
                                    await asyncio.shield(drained)
                                except asyncio.CancelledError:
                                    continue
                            self.prefetch = None
                        def cleanup():
                            for directory in (work, next_work):
                                if directory is not None:
                                    shutil.rmtree(directory, ignore_errors=True)

                        await run_blocking(cleanup)
            return SENT if len(op['confirmed']) == 1 else _note('✅ Скачивание видео завершено.', op)
        except asyncio.CancelledError:
            return _note(UNKNOWN if self.sending else PAUSED, op)
        except hls.VideoError as exc:
            return _note(UNKNOWN if self.sending else f'{exc}\nВидеозадача сохранена. Откройте /video.', op)
        except TimeoutError:
            return _note(UNKNOWN if self.sending else f'Истекло время подготовки. {PAUSED}', op)
        except (TelegramError, aiohttp.ClientError, OSError):
            return _note(UNKNOWN if self.sending else f'Ошибка чтения или записи данных. {PAUSED}', op)
        finally:
            self.sending = False
