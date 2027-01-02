"""Ordered private video delivery using a single media slot."""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from datetime import timedelta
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
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from src import admin_access, config, resource_slot, telegram_menus, video_range_index as timeline, video_range_parts as parts
from src.file_lock import try_lock_file
from src.html_sender import SENDER_KEY
from src.maintenance import admission_closed
from src.twitch_api import video_hls as hls
from src.additional_video import provider
from src.video_range_state import PARKED, State
from src.video_timing import PartTiming, count, measure, measure_send, profile_part, timed
from src.workers.worker_io import run_blocking
from src.vod_start_guard import start_guard

KEY = 'tdb_video_fragments'
GIB = 1024**3
MIB = 1024**2
RESERVE = 12 * GIB
WORK = 7 * GIB
LOCAL_API_ROOT = Path('/var/lib/tdb-bot-api')
VIDEO_MEMORY_MIB = dict(processing=180, sending=220, overlap=300, speculation=350)
# Next part at worst, including a candidate, an uncommitted segment/map
# and the same half-GiB headroom used by the existing runtime guard.
_OVERLAP_WORK = (parts.WINDOW + hls.MAX_VIDEO_BYTES + parts.DISK_EXCESS
                 + hls.MAX_SEGMENT_BYTES + 2 * parts.MAX_INIT + 512 * MIB)
SENT = '✅ Видео отправлено'
COMPLETED = '✅ Скачивание видео завершено'
BUSY = 'Сейчас скачивается другое видео.'
VIDEO_CANCELLED = '⚠️ Скачивание видео отменено'
OWN_ACTIVE = 'Ваше видео обрабатывается. Откройте /video.'
OWN_SAVED = 'У вас есть сохранённое скачивание видео. Откройте /video.'
FENCED = 'Видео временно недоступно: ожидается проверка предыдущей отправки.'
UNAVAILABLE = 'Скачивание видео временно недоступно.'
MAINTENANCE = 'Сейчас проводится обслуживание. Попробуйте позже.'
PREMIUM_LIMIT = 'Без Premium доступен диапазон до 5 минут.'
FREE_SECONDS = 300
EDGE_SECONDS = 10
CANCELLED = 'Подготовка видео отменена.'
PREPARATION_STOPPED = 'Подготовка остановлена. Продолжить можно через /video.'
UNKNOWN = 'Не удалось подтвердить отправку. Проверьте чат и откройте /video.'
PAUSED = 'Загрузка видео приостановлена. Продолжить можно через /video.'
_SEND_TIMEOUT = 2160
_DISK_TOLERANCE = 256 * MIB
_SETTLE_TIMEOUT = 90
_SETTLE_INTERVAL = 3
_FENCE_RETRY_DELAY = 2
_FENCE_MAX_RETRY_DELAY = 8
_UPLOAD_FENCE = ('Не подтверждено завершение прежнего экземпляра Local Bot API. '
                 'Сверьте чат и проверьте состояние задачи через /video.')
_DISK_PAUSE = ('Свободное место снизилось. Нельзя отличить задержку очистки Local Bot API '
               'от расхода диска другими службами. Продолжите после освобождения места.')
_SPOOL_FILE = re.compile(r'(?:fragment-[a-z0-9_]{8}\.mp4|\.video-checkpoint-[a-z0-9_]{8})')
_SPOOL_DIRECTORY = re.compile(r'range-work-[a-z0-9_]{8}')
log = logging.getLogger(__name__)


def available(app, owner, chat):
    return (type(owner) is int and 0 < owner <= 2**63 - 1 and owner == chat
            and getattr(getattr(app, 'bot', None), 'local_mode', False) is True
            and service(app) is not None)


def free_limit(owner):
    return None if admin_access.role(owner) in ('owner', 'delegate') else FREE_SECONDS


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
            manager.park_idle()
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
    api = LOCAL_API_ROOT
    if not api.is_dir():
        return (root,)
    # The Local API owns one extra multipart copy. Never remove its files.
    return (root,) if root.stat().st_dev == api.stat().st_dev else (root, api)


def _disk_work(disks):
    return (WORK,) if len(disks) == 1 else (5 * GIB, 2 * GIB)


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


def local_api_invocation():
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
    def __init__(self, root, credit=0, *, html_pending=0):
        self.disks = _disk_paths(root)
        self.html_pending = html_pending
        self.free = [shutil.disk_usage(path).free for path in self.disks]
        self.free[0] += credit
        self.anon_path = _anon_path()
        self.baseline = _linux_value(self.anon_path, 'anon') if self.anon_path else None
        self.check_start(credit)

    def check_disk(self, path, expected):
        # A previous HTML delivery may still write on the Local API filesystem.
        check_space(path, expected + (self.html_pending if path == self.disks[-1] else 0))

    def check_start(self, credit=0):
        for i, (path, needed) in enumerate(zip(self.disks, _disk_work(self.disks))):
            self.check_disk(path, needed - (0 if i else credit))
        self.memory(VIDEO_MEMORY_MIB['overlap'])

    def can_overlap(self, outgoing):
        # Require a known shared filesystem. Count the file being sent, a
        # multipart copy and a separate TDLib copy even when the latter is absent.
        if not self.shared() or 3 * outgoing + _OVERLAP_WORK > WORK:
            return False
        try:
            self.check_disk(self.disks[0], 2 * outgoing + _OVERLAP_WORK)
            self.memory(VIDEO_MEMORY_MIB['speculation'])
        except hls.VideoError:
            return False
        return True

    def shared(self):
        return len(self.disks) == 1 and LOCAL_API_ROOT.is_dir() and self.baseline is not None

    def partial_window(self, outgoing):
        if not self.shared():
            return 0
        try:
            self.memory(VIDEO_MEMORY_MIB['speculation'])
        except hls.VideoError:
            return 0
        copies = 2 * outgoing + 512 * MIB
        limit = min(WORK - outgoing - copies,
                    shutil.disk_usage(self.disks[0]).free - RESERVE - self.html_pending - copies,
                    parts.WINDOW)
        return limit if limit >= hls.MAX_SEGMENT_BYTES + parts.MAX_INIT else 0

    def overlap_guard(self, outgoing, pid=None):
        self.guard(pid)
        # Conservatively leave room for both upload copies even if one
        # already exists. Resource pressure aborts only speculative work.
        self.check_disk(self.disks[0], 2 * outgoing + 512 * MIB)
        self.memory(VIDEO_MEMORY_MIB['overlap'])

    def memory(self, minimum):
        free = _linux_value(Path('/proc/meminfo'), 'MemAvailable:')
        if free is not None and free * 1024 < minimum * MIB:
            raise hls.VideoError('Недостаточно доступной памяти. Продолжите позже через /video.')
        anon = _linux_value(self.anon_path, 'anon') if self.anon_path else None
        if anon is not None and self.baseline is not None and anon - self.baseline > 160 * MIB:
            raise hls.VideoError('Подготовка видео достигла бюджета памяти. Продолжите позже через /video.')

    def guard(self, pid=None):
        for path in self.disks:
            self.check_disk(path, 512 * MIB)
        self.memory(VIDEO_MEMORY_MIB['processing'])
        if pid:
            rss = _linux_value(Path(f'/proc/{pid}/status'), 'VmRSS:')
            if rss is not None and rss * 1024 > 128 * MIB:
                raise hls.VideoError('FFmpeg достиг бюджета памяти. Продолжите позже через /video.')

    def before_send(self, size):
        self.check_disk(self.disks[-1], size + 512 * MIB)
        self.memory(VIDEO_MEMORY_MIB['sending'])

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
        self.active_owner = None
        self.operation = None
        self.intermediate = False
        self.user_cancelled = False
        self.fence_notice_attempted = None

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

    def status(self, owner):
        if self.active:
            return OWN_ACTIVE if self.active_owner == owner else BUSY
        op = self.state.read()
        if op is not None and op['owner'] != owner and (op['sending'] or op['settle_free'] is not None):
            return FENCED
        if op is not None and op['owner'] == owner or self.state.saved(owner) is not None:
            return OWN_SAVED
        return self.service_status()

    def api_disk_floor(self):
        return RESERVE + _disk_work(_disk_paths(self.root))[-1]

    def owns_upload_budget(self):
        if self.active:
            return True
        op = self.state.read()
        return op is not None and (op['sending'] is not None or op['settle_free'] is not None)

    def html_budget(self):
        sender = self.app.bot_data.get(SENDER_KEY)
        return sender.local_budget() if sender is not None else None

    def budget(self, credit=0):
        html = self.html_budget()
        if html is not None:
            html.probe_pending()
        return Budget(self.root, credit, html_pending=html.pending if html is not None else 0)

    def slot_ready(self):
        if self.active:
            return False
        try:
            if (html := self.html_budget()) is not None and html.active:
                return False
            if self.service_status():
                return False
            with self.spool(clean=False):
                op = self.state.read()
                if op is not None and not self.state.can_park(op):
                    return False
                self.budget()
        except (OSError, hls.VideoError):
            return False
        return True

    def service_status(self):
        if self.closing or not self.app.running:
            return UNAVAILABLE
        if admission_closed(self.app):
            return MAINTENANCE
        with start_guard(check_resources=False) as allowed:
            return None if allowed else MAINTENANCE

    def admission(self, owner, chat):
        if not available(self.app, owner, chat):
            raise hls.VideoError(UNAVAILABLE)
        if self.active:
            raise hls.VideoError(OWN_ACTIVE if self.active_owner == owner else BUSY)
        if reason := self.service_status():
            raise hls.VideoError(reason)
        if (html := self.html_budget()) is not None and html.active:
            raise hls.VideoError('Сейчас отправляется HTML. Попробуйте скачать видео позже.')

    def allowed(self, owner, chat):
        return (available(self.app, owner, chat) and not self.closing and self.app.running
                and not admission_closed(self.app))

    def park_idle(self):
        with self.state.metadata():
            op = self.state.read()
            if op is not None and self.state.can_park(op):
                self.state.park(op)

    @staticmethod
    def validate_range(interval, duration, limit):
        start, end = interval
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= duration:
            raise hls.VideoError('Проверьте границы фрагмента.')
        if limit is not None and end - start > limit:
            raise hls.VideoError(PREMIUM_LIMIT)

    def start(self, owner, chat, interval, quality, progress, *, vod, duration, card='',
              caption=None, reply_markup=None, cover=None, live_index=None, source=None):
        self.admission(owner, chat)
        if source is not None:
            provider.require_enabled(owner)
            identity = provider.source_identity(source)
            if vod is not None or live_index is not None or duration != identity.duration or _rendition(quality) != _rendition(provider.quality()):
                raise hls.VideoError(provider.INVALID_PLAYLIST)
        elif vod is None:
            raise hls.VideoError(UNAVAILABLE)
        limit = None if source is not None else free_limit(owner)
        self.validate_range(interval, duration, limit)
        if live_index is not None:
            self.validate_edges(live_index, interval, limit)
        with self.spool(clean=False):
            self.park_idle()
            with self.state.metadata():
                if reason := self.status(owner):
                    raise hls.VideoError(reason)
                self.state.check_capacity()
                operation = dict(version=1, id=secrets.token_hex(16), owner=owner, chat=chat, vod=vod,
                                 duration=duration, interval=list(interval), quality=_rendition(quality),
                                 card=card, cover=cover, anchor=None, total=None, cursor=0, confirmed=[], sending=None,
                                 disk_budget=self.budget().checkpoint(), settle_free=None)
                if source is not None:
                    operation['source'] = source
                if live_index is not None:
                    operation.update(live=True, anchor=live_index.anchor, total=len(live_index))
                elif operation['interval'] == [0, duration]:
                    # Absent on legacy jobs, which keep their original destination.
                    operation['topic_id'] = None
                self.state.save(operation)
        return self.launch(operation, progress, caption, reply_markup, retry=False, limit=limit)

    def resume(self, owner, chat, operation_id, progress, caption, reply_markup, *, retry=False):
        self.admission(owner, chat)
        with self.spool():
            self.park_idle()
            with self.state.metadata():
                op = self.current(owner, chat, operation_id)
                if 'source' in op:
                    provider.require_enabled(owner)
                    limit = None
                else:
                    limit = free_limit(owner)
                active = self.state.read()
                if active is not None and active['id'] != op['id']:
                    raise hls.VideoError(FENCED)
                if op.get('closed'):
                    raise hls.VideoError('Скачивание закрыто. Откройте /video recover для проверки.')
                if bool(op['sending']) != retry:
                    raise hls.VideoError('Сначала уточните результат отправки через /video.')
                self.validate_range(op['interval'], op['duration'], limit)
                budget = self.budget()
                if active is None:
                    op = self.state.activate(op, disk_budget=budget.checkpoint())
        return self.launch(op, progress, caption, reply_markup, retry=retry, limit=limit)

    def current(self, owner, chat, operation_id=None):
        if not available(self.app, owner, chat):
            raise hls.VideoError('Действие недоступно.')
        op = self.own_checkpoint(owner, chat)
        if not op or (operation_id and op['id'] != operation_id):
            raise hls.VideoError('Скачивание видео уже завершено или недоступно.')
        return op

    def own_checkpoint(self, owner, chat):
        op = self.state.read()
        if op is None or (op['owner'], op['chat']) != (owner, chat):
            op = self.state.saved(owner)
        if op is not None and (op['owner'], op['chat']) != (owner, chat):
            return None
        return op

    def menu_video(self, owner):
        if self.active and self.active_owner == owner:
            return True
        operation = self.own_checkpoint(owner, owner)
        return operation is not None and not operation.get('closed')

    def menu_users(self):
        users = {int(match[1]) for path in self.root.iterdir() if (match := PARKED.fullmatch(path.name))
                 and 0 < int(match[1]) <= 2**63 - 1}
        operation = self.state.read()
        if operation is not None:
            users.add(operation['owner'])
        return users

    def abandon(self, owner, chat, operation_id):
        with self.state.metadata():
            parked = self.state.saved(owner) if available(self.app, owner, chat) else None
            if parked and parked['id'] == operation_id:
                self.state.discard(owner)
                telegram_menus.changed(self.app, owner)
                return VIDEO_CANCELLED
        if self.active:
            raise hls.VideoError(OWN_ACTIVE if self.active_owner == owner else BUSY)
        with self.spool(clean=False):
            operation = self.current(owner, chat, operation_id)
            active = self.state.read()
            if active is None or active['id'] != operation['id']:
                raise hls.VideoError('Действие недоступно.')
            if operation['sending'] or operation['settle_free'] is not None:
                operation['closed'] = True
                self.state.save(operation)
                telegram_menus.changed(self.app, owner)
                return _note('Скачивание закрыто. Видеослот защищён до проверки отправки и диска. '
                             'Если карточка потеряна, используйте /video recover.',
                             operation)
            self.state.save(None)
        telegram_menus.changed(self.app, owner)
        return VIDEO_CANCELLED

    async def release(self, owner, chat, operation_id, *, admin=False):
        if not available(self.app, owner, chat) or (admin and owner != config.get_admin_user_id()):
            raise hls.VideoError('Действие недоступно.')
        if self.active:
            raise hls.VideoError(OWN_ACTIVE if self.active_owner == owner else BUSY)
        with self.spool():
            op = self.state.read()
            if (not op or op['id'] != operation_id or (not admin and
                    (op['owner'], op['chat']) != (owner, chat))):
                raise hls.VideoError('Действие недоступно.')
            if not (op['sending'] or op['settle_free'] is not None) or (not admin and not op.get('closed')):
                raise hls.VideoError('Действие недоступно.')
            budget = self.budget()
            if op['sending']:
                await self.check_upload_release(op, budget)
                op = self.state.read()
                assert op is not None and op['id'] == operation_id
            else:
                budget.check_released(budget.expected(op.get('disk_budget'), op['settle_free']))
            if op.get('closed'):
                self.state.save(None)
                telegram_menus.changed(self.app, op['owner'])
                return 'Видеослот освобождён. Отправленные файлы остались в чате.'
            if op['sending']:
                op['sending'] = dict(op['sending'], released=True)
            op['settle_free'] = None
            self.state.save(op)
            self.park_idle()
        telegram_menus.changed(self.app, op['owner'])
        return 'Видеослот освобождён. Скачивание видео сохранено.'

    def confirm(self, owner, chat, message):
        if self.active:
            raise hls.VideoError(OWN_ACTIVE if self.active_owner == owner else BUSY)
        with self.spool(clean=False):
            operation = self.current(owner, chat)
            delivery = operation['sending']
            video = getattr(message, 'video', None)
            if (not delivery or video is None or getattr(message.from_user, 'id', None) != self.app.bot.id
                    or message.chat_id != chat or type(message.message_id) is not int or message.message_id <= 0
                    or any(part['message_id'] == message.message_id for part in operation['confirmed'])
                    or video.file_name != filename(operation, delivery['number'])
                    or video.file_size != delivery['size']):
                raise hls.VideoError('Ответьте /video на видео именно этой неподтверждённой части.')
            subject = 'Видео подтверждено.' if pending_part_number(operation) is None else 'Часть подтверждена.'
            active = self.state.read()
            if active is None:
                with self.state.metadata():
                    self.state.activate(operation)
            elif active['id'] != operation['id']:
                raise hls.VideoError(FENCED)
            self.commit(operation, message)
            try:
                if operation['settle_free'] is not None:
                    budget = self.budget()
                    budget.check_released(budget.expected(operation.get('disk_budget'), operation['settle_free']))
            except hls.VideoError:
                pass  # The confirmed upload still holds the durable disk fence.
            else:
                if operation.get('closed'):
                    self.state.save(None)
                    telegram_menus.changed(self.app, owner)
                    return f'{subject} Видеослот освобождён.'
                operation['settle_free'] = None
                self.state.save(operation)
                self.park_idle()
        if operation.get('closed'):
            return f'{subject} Откройте /video recover, чтобы освободить видеослот.'
        if delivery['next'] == operation['total']:
            return f'{subject} Откройте /video, чтобы завершить задачу.'
        return f'{subject} Откройте /video для продолжения.'

    def bind_control(self, owner, key, message_id, photo, *, stop_reason=None):
        updates = {} if message_id is None else {'control': {'message': message_id, 'photo': photo}}
        if stop_reason is not None:
            updates['stop_reason'] = stop_reason
        with self.state.metadata():
            parked = self.state.saved(owner)
            if parked is not None and parked['id'] == key:
                target = self.root / self.state.user_name(owner)
                self.state.save(dict(parked, **updates), path=target)
                return
            active = self.state.read()
            if active is None or (active['owner'], active['id']) != (owner, key):
                return
            self.state.save(dict(active, **updates))
            if self.operation is not None and self.operation['id'] == key:
                self.operation.update(updates)

    def launch(self, op, progress, caption, reply_markup, *, retry=False, limit=None):
        self.pause_requested = False
        self.user_cancelled = False
        self.active_owner = op['owner']
        self.operation = op
        self.task = asyncio.create_task(self._run(op, progress, caption, reply_markup, retry=retry, limit=limit),
                                        name='tdb-video-range')
        telegram_menus.changed(self.app, op['owner'])
        self.task.add_done_callback(lambda _: telegram_menus.changed(self.app, op['owner']))
        return self.task

    @staticmethod
    def fence_notice_key(operation):
        if not operation or operation.get('fence_notified'):
            return None
        delivery = operation['sending']
        if delivery and delivery.get('released') is not True:
            return operation['id'], 'sending', delivery['nonce']
        if operation['settle_free'] is not None:
            return operation['id'], 'settle', operation['cursor']
        return None

    async def notify_blocked(self):
        owner = config.get_admin_user_id()
        if owner is None:
            return
        try:
            with self.spool(clean=False):
                key = self.fence_notice_key(self.state.read())
                if key is None or key == self.fence_notice_attempted:
                    return
                self.fence_notice_attempted = key
            for attempt in range(2):
                try:
                    async with asyncio.timeout(8):
                        await self.app.bot.send_message(owner, FENCED + ' Откройте /video resolve для проверки.')
                except (NetworkError, RetryAfter, TimeoutError) as exc:
                    delay = _FENCE_RETRY_DELAY
                    if isinstance(exc, RetryAfter):
                        wait = exc.retry_after
                        delay = max(delay, wait.total_seconds() if isinstance(wait, timedelta) else wait)
                    if attempt or delay > _FENCE_MAX_RETRY_DELAY:
                        raise
                    await asyncio.sleep(delay)
                    with self.spool(clean=False):
                        if self.fence_notice_key(self.state.read()) != key:
                            return
                else:
                    with self.spool(clean=False):
                        op = self.state.read()
                        if self.fence_notice_key(op) == key:
                            self.state.save(dict(op, fence_notified=True))
                    return
        except (hls.VideoError, OSError, TelegramError, TimeoutError):
            log.warning('video_fence_notification_unavailable')

    def pause_after_part(self):
        self.pause_requested = True
        if self.prefetch is not None:
            self.prefetch.cancel()

    def cancel(self, task):
        if not self.active or task is not self.task or task.cancelling():
            return False
        if self.sending:
            if not self.intermediate or self.pause_requested:
                return False
            self.pause_after_part()
            return True
        self.user_cancelled = True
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
        committed = {key: value for key, value in sent.items() if key not in ('disk_free', 'nonce', 'fence_invocation', 'released')}
        committed.update(message_id=message.message_id, file_id=video.file_id)
        settle_free = None if sent.get('released') is True else sent['disk_free']
        updated = dict(op, confirmed=[*op['confirmed'], committed], cursor=sent['next'], sending=None,
                       settle_free=settle_free, fence_notified=False)
        self.state.save(updated)
        op.update(updated)

    async def index(self, session, op, path):
        async with asyncio.timeout(130):
            if 'source' in op:
                identity = provider.source_identity(op['source'])
                if op['duration'] != identity.duration or op['quality'] != _rendition(provider.quality()):
                    raise hls.VideoError(provider.CHANGED)
                # Capture Premium at start/resume, as for Twitch.
                def accepted():
                    return self.operation is op and self.active

                record = await provider.resolve(session, op['owner'], identity, accepted=accepted)
                data = await provider.fetch_playlist(session, op['owner'], record, accepted=accepted)
                return await resource_slot.blocking('hls_range_index', provider.parse_selection, data, identity,
                    op['source']['playlist_sha256'], *op['interval'], op['owner'], accepted=accepted,
                    check=lambda: self.local_admission(op, self.budget().guard))
            live = op.get('live') is True
            if live:
                _, qualities, _ = await hls.qualities(session, op['vod'], allow_live=True)
                duration = op['duration']
            else:
                duration, qualities = await hls.qualities(session, op['vod'])
            matches = [quality for quality in qualities if _rendition(quality) == op['quality']]
            if duration != op['duration'] or len(matches) != 1:
                raise hls.VideoError('Выбранная дорожка или длительность VOD изменилась.')
            quality = matches[0]
            with path.open('w+b') as file:
                await hls._fetch(session, quality.url, timeline.MAX_MANIFEST, target=file)
                file.seek(0)
                return await resource_slot.blocking('hls_range_index', timeline.parse, file, quality.url,
                    *op['interval'], duration, live=live, check=lambda: self.local_admission(op, self.budget().guard))

    @staticmethod
    def validate_edges(index, interval, limit):
        start, end = (value * timeline.SECOND for value in interval)
        edge = EDGE_SECONDS * timeline.SECOND
        if limit is not None and (start - index[0].start > edge or index[len(index)-1].end - end > edge
                                  or index[len(index)-1].end - index[0].start > (limit + 2*EDGE_SECONDS)*timeline.SECOND):
            raise hls.VideoError('Границы сегментов Twitch слишком далеко от фрагмента. Выберите меньший диапазон.')

    @timed('hls_manifest_index')
    async def checked_index(self, session, op, work, limit):
        playlist = work/'playlist'
        index = await self.index(session, op, playlist)
        playlist.unlink(missing_ok=True)
        cursor = op['cursor']
        self.validate_edges(index, op['interval'], limit)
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
        invocation = await asyncio.to_thread(local_api_invocation)
        if invocation:
            saved = self.state.read()
            if saved and saved['id'] == op['id'] and saved['sending'] == op['sending']:
                marker = dict(saved['sending'], fence_invocation=invocation)
                self.state.save(dict(saved, sending=marker))
                op['sending'] = marker

    async def check_upload_release(self, op, budget):
        pending = op['sending']
        if pending.get('released') is True:
            # The previous invocation and disk were already checked at release.
            # The saved part retains its original bounds and integrity proof.
            budget.check_released(budget.expected(op.get('disk_budget')))
            return
        observed = pending.get('fence_invocation')
        invocation = await asyncio.to_thread(local_api_invocation)
        if observed is None and invocation:
            # A crash can prevent the post-request observation. Pin the
            # current invocation before permitting any possible successor.
            marker = dict(pending, fence_invocation=invocation)
            latest = self.state.read()
            if latest is not None and latest['id'] == op['id'] and latest['sending'] == pending:
                self.state.save(dict(latest, sending=marker))
                op['sending'] = marker
        if not observed or not invocation or invocation == observed:
            raise hls.VideoError(_UPLOAD_FENCE)
        budget.check_released(budget.expected(op.get('disk_budget'), pending['disk_free']))

    async def create_topic(self, op):
        uncertain = 'Создание темы не подтверждено. Проверьте чат и закройте задачу перед новой попыткой.'
        if op['topic_id'] is not None:
            raise hls.VideoError(uncertain)
        # Telegram has no idempotency key. A crash or timeout must not create a second topic.
        op['topic_id'] = 'creating'
        self.state.save(op)
        try:
            topic = await self.app.bot.create_forum_topic(chat_id=op['chat'], name='⚫️')
        except (BadRequest, Forbidden, RetryAfter) as exc:
            self.verify_checkpoint(op)
            op['topic_id'] = None
            self.state.save(op)
            raise hls.VideoError('Telegram отклонил создание темы. Проверьте доступность тем и повторите позже.') from exc
        except (TelegramError, OSError, TimeoutError) as exc:
            raise hls.VideoError(uncertain) from exc
        thread = getattr(topic, 'message_thread_id', None)
        if type(thread) is not int or thread <= 0:
            raise hls.VideoError(uncertain)
        self.verify_checkpoint(op)
        self.state.save(dict(op, topic_id=thread))
        op['topic_id'] = thread

    async def deliver(self, op, part, output, progress, caption, reply_markup, budget, overlap):
        number = len(op['confirmed']) + 1
        part_number = number if number > 1 or part.next_cursor < op['total'] else None
        intermediate = part.next_cursor < op['total']
        await progress('send', None, part_number, can_pause=intermediate)
        # An awaited Telegram edit can give maintenance a chance to close admission.
        if self.pause_requested or not self.allowed(op['owner'], op['chat']) or not self.source_allowed(op):
            return False
        with start_guard(check_resources=False) as allowed:
            if not allowed:
                return False
        budget.before_send(part.size)
        op['fence_notified'] = False
        op['sending'] = dict(number=number, nonce=secrets.token_hex(6), start=str(part.start), end=str(part.end), size=part.size,
                             sha256=part.digest, next=part.next_cursor, disk_free=budget.free)
        self.state.save(op)
        self.sending = True
        self.intermediate = intermediate
        try:
            overlap(number)
            async with asyncio.timeout(_SEND_TIMEOUT):
                with measure_send(), output.open('rb') as stream:
                    message = await self.app.bot.send_video(
                        chat_id=op['chat'], video=InputFile(stream, filename=filename(op, number), read_file_handle=False),
                        **({'message_thread_id': op['topic_id']} if 'topic_id' in op else {}),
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
        self.sending = self.intermediate = False
        return True

    @staticmethod
    def percent(index, cursor):
        begin, end = index[0].start, index[len(index)-1].end
        point = index[cursor-1].end if cursor else begin
        return min(99, int((point-begin) * 100 / (end-begin)))

    def verify_checkpoint(self, op):
        saved = self.state.read()
        if (saved is None or saved['id'] != op['id'] or saved['cursor'] != op['cursor']
                or (saved['owner'], saved['chat']) != (op['owner'], op['chat'])
                or saved.get('topic_id', False) != op.get('topic_id', False)
                or saved['sending'] != op['sending'] or saved.get('closed')
                or saved.get('source') != op.get('source') or saved.get('vod') != op.get('vod')):
            raise hls.VideoError('Контрольная запись изменилась. Проверьте /video.')

    async def settle(self, op, budget, credit=0):
        expected = budget.expected(op.get('disk_budget'), op['settle_free'])
        if op['settle_free'] is not None:
            await budget.settle(expected, credit)
            op['settle_free'] = None
            self.state.save(op)
        else:
            budget.check_released(expected, credit)

    def local_admission(self, operation, guard):
        # The private video spool lease prevents independent checkpoint
        # changes during preparation. _run verifies the durable prefix.
        if (self.closing or self.pause_requested or operation is None or self.operation is not operation
                or not self.allowed(operation['owner'], operation['chat']) or not self.source_allowed(operation)):
            raise resource_slot.SlotUnavailable('video_admission_closed')
        guard()

    def source_allowed(self, operation):
        return 'source' not in operation or (self.operation is operation and self.active and provider.configured())

    async def prepare(self, session, index, cursor, ratio, lease, work, guard, progress, stop=None, gate=None):
        output = work / 'part.mp4'
        await progress('prepare', self.percent(index, cursor))

        async def collecting(end):
            await progress('prepare', self.percent(index, end))

        async def phase(stage):
            await progress(stage, None)

        if resource_slot.enabled():
            operation = self.operation
            budget_guard = guard

            def guard(pid=None):
                if pid is None:
                    self.local_admission(operation, budget_guard)
                else:
                    budget_guard(pid)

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
        except hls.SourceAccessError:
            raise
        except (hls.VideoError, aiohttp.ClientError, OSError, TimeoutError):
            count('pipeline_fallback')
        self.prefetch = None
        return None

    async def _run(self, op, progress, caption, reply_markup, *, retry=False, limit=None):
        index = cached = work = next_work = None
        ratio = None
        can_refresh = True
        try:
            with self.spool() as lease:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                    try:
                        while op['total'] is None or op['cursor'] < op['total']:
                            if self.pause_requested or not self.allowed(op['owner'], op['chat']) or not self.source_allowed(op):
                                return _note('Скачивание видео приостановлено. Продолжить можно через /video.', op)
                            with start_guard(check_resources=False) as allowed:
                                if not allowed:
                                    return _note(PAUSED, op)
                            self.verify_checkpoint(op)
                            if 'topic_id' in op and type(op['topic_id']) is not int:
                                await self.create_topic(op)
                                continue  # Recheck pause, access and maintenance after Telegram I/O.
                            work = cached.work if cached else Path(tempfile.mkdtemp(prefix='range-work-', dir=self.root))
                            credit = cached.allocated() if cached else 0
                            with profile_part(len(op['confirmed']) + 1, cached.timing if cached else None):
                                budget = self.budget(credit)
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
                                        index = await self.checked_index(session, op, work, limit)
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
                                        index = await self.checked_index(session, op, work, limit)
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
                            await self.settle(op, self.budget())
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
            return SENT if len(op['confirmed']) == 1 else _note(COMPLETED, op)
        except asyncio.CancelledError:
            if self.sending:
                return _note(UNKNOWN, op)
            return _note(PREPARATION_STOPPED if self.user_cancelled else PAUSED, op)
        except hls.VideoError as exc:
            message = str(exc).replace('Twitch', 'сервиса').replace('VodVod', 'Сервис') if 'source' in op else str(exc)
            return _note(UNKNOWN if self.sending else f'{message}\nСкачивание видео сохранено. Откройте /video.', op)
        except resource_slot.SlotUnavailable:
            return _note(UNKNOWN if self.sending else PAUSED, op)
        except TimeoutError:
            return _note(UNKNOWN if self.sending else f'Истекло время подготовки. {PAUSED}', op)
        except (TelegramError, aiohttp.ClientError, OSError):
            return _note(UNKNOWN if self.sending else f'Ошибка чтения или записи данных. {PAUSED}', op)
        finally:
            self.sending = self.intermediate = False
            try:
                with self.spool(clean=False):
                    self.park_idle()
            except (hls.VideoError, OSError):
                log.warning('video_checkpoint_park_unavailable')
            if not self.closing and getattr(self.app, 'create_task', None) is not None:
                self.app.create_task(self.notify_blocked())
