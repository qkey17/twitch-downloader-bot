"""Owner-only sequential video delivery using the existing media slot."""
import asyncio
from contextlib import contextmanager
from decimal import Decimal
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile

import aiohttp
from telegram import InputFile
from telegram.error import TelegramError

from src import config, video_range_index as timeline, video_range_parts as parts
from src.file_lock import try_lock_file
from src.maintenance import admission_closed
from src.twitch_api import video_hls as hls
from src.video_range_state import State
from src.vod_start_guard import start_guard

KEY = 'tdb_video_fragments'
GIB = 1024**3
MIB = 1024**2
RESERVE = 12 * GIB
WORK = 7 * GIB
SENT = 'Видео отправлено.'
CANCELLED = 'Подготовка видео отменена.'
UNKNOWN = 'Не удалось подтвердить отправку. Проверьте чат и откройте /video.'
PAUSED = 'Загрузка видео приостановлена. Продолжить можно через /video.'
_SEND_TIMEOUT = 2160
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
    api = Path('/var/lib/tdb-bot-api')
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


class Budget:
    def __init__(self, root):
        self.disks = _disk_paths(root)
        self.free = [shutil.disk_usage(path).free for path in self.disks]
        self.anon_path = _anon_path()
        self.baseline = _linux_value(self.anon_path, 'anon') if self.anon_path else None
        self.check_start()

    def check_start(self):
        for path in self.disks:
            check_space(path, WORK if len(self.disks) == 1 else (5 * GIB if path == self.disks[0] else 2 * GIB))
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

    async def settle(self, expected):
        if len(expected) != len(self.disks):
            raise hls.VideoError('Изменилась файловая система временных файлов видео.')
        try:
            async with asyncio.timeout(90):
                while True:
                    if all(shutil.disk_usage(path).free >= free - 256 * MIB
                           for path, free in zip(self.disks, expected)):
                        self.check_start()
                        return
                    await asyncio.sleep(3)
        except TimeoutError:
            raise hls.VideoError('После отправки диск не успел освободиться.') from None


def filename(operation, part_number):
    return f'TCD-{operation["id"]}-{part_number}.mp4'


def _rendition(quality):
    return [quality.label, quality.bandwidth, quality.fps]


def _note(message, operation):
    sent = operation['confirmed']
    if sent:
        left, right = hls.clock(Decimal(sent[0]['start'])), hls.clock(Decimal(sent[-1]['end']))
        message += f'\nДоставлено: {left} – {right}. Частей: {len(sent)}.'
    return message


class VideoJobs:
    def __init__(self, app, root):
        self.app = app
        self.root = root
        self.state = State(root)
        self.task = None
        self.sending = False
        self.closing = False
        self.pause_requested = False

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
        Budget(self.root)
        operation = dict(version=1, id=secrets.token_hex(16), owner=owner, chat=chat, vod=vod,
                         duration=duration, interval=list(interval), quality=_rendition(quality),
                         card=card, anchor=None, total=None, cursor=0, confirmed=[], sending=None, settle_free=None)
        with self.spool(clean=False):
            if self.state.read() is not None:
                raise hls.VideoError('Есть незавершённая видеозадача. Откройте /video.')
            self.state.save(operation)
        return self.launch(operation, progress, caption, reply_markup)

    def resume(self, owner, chat, operation_id, progress, caption, reply_markup, *, retry=False):
        self.admission(owner, chat)
        Budget(self.root)
        with self.spool(clean=False):
            op = self.current(owner, chat, operation_id)
            if bool(op['sending']) != retry:
                raise hls.VideoError('Сначала уточните результат отправки через /video.')
            if retry:
                op['sending'] = None  # Only after the owner explicitly confirms there is no video.
                self.state.save(op)
        return self.launch(op, progress, caption, reply_markup)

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
            self.state.save(None)
        return _note('Видеозадача закрыта. Отправленные файлы остались в чате.', operation)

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
            self.commit(operation, message)
        return 'Часть подтверждена. Откройте /video для продолжения.'

    def launch(self, op, progress, caption, reply_markup):
        self.pause_requested = False
        self.task = asyncio.create_task(self._run(op, progress, caption, reply_markup), name='tdb-video-range')
        return self.task

    def pause_after_part(self):
        self.pause_requested = True

    def cancel(self, task):
        if self.active and task is self.task and not task.cancelling() and not self.sending:
            return task.cancel()
        return False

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
        committed = {key: value for key, value in sent.items() if key not in ('disk_free', 'nonce')}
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

    async def deliver(self, op, part, output, progress, caption, reply_markup, percent, disk_free):
        number = len(op['confirmed']) + 1
        multiple = number != 1 or part.next_cursor < op['total']
        await progress('send', percent, number)
        op['sending'] = dict(number=number, nonce=secrets.token_hex(6), start=str(part.start), end=str(part.end), size=part.size,
                             sha256=part.digest, next=part.next_cursor, disk_free=disk_free)
        self.state.save(op)
        self.sending = True
        async with asyncio.timeout(_SEND_TIMEOUT):
            with output.open('rb') as stream:
                message = await self.app.bot.send_video(
                    chat_id=op['chat'], video=InputFile(stream, filename=filename(op, number), read_file_handle=False),
                    supports_streaming=True, width=part.width, height=part.height,
                    duration=round(part.end - part.start), caption=caption(part.start, part.end, number if multiple else None)
                    if caption else None, parse_mode='HTML', reply_markup=reply_markup,
                    connect_timeout=5, pool_timeout=5, write_timeout=360, read_timeout=1800)
        self.commit(op, message)
        self.sending = False

    @staticmethod
    def percent(index, cursor):
        begin, end = index[0].start, index[len(index)-1].end
        point = index[cursor-1].end if cursor else begin
        return min(99, int((point-begin) * 100 / (end-begin)))

    def verify_checkpoint(self, op):
        saved = self.state.read()
        if (saved is None or saved['id'] != op['id'] or saved['cursor'] != op['cursor']
                or saved['sending'] is not None):
            raise hls.VideoError('Контрольная запись изменилась. Проверьте /video.')

    async def settle(self, op, budget):
        if op['settle_free'] is not None:
            await budget.settle(op['settle_free'])
            op['settle_free'] = None
            self.state.save(op)

    async def _run(self, op, progress, caption, reply_markup):
        index = None
        ratio = None
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                while op['total'] is None or op['cursor'] < op['total']:
                    if self.pause_requested or not self.allowed(op['owner'], op['chat']):
                        return _note('Видеозадача приостановлена для обслуживания. Продолжить можно через /video.', op)
                    with start_guard(check_resources=False) as allowed:
                        if not allowed:
                            return _note(PAUSED, op)
                    with self.spool() as lease:
                        self.verify_checkpoint(op)
                        budget = Budget(self.root)
                        await self.settle(op, budget)
                        budget = Budget(self.root)
                        with tempfile.TemporaryDirectory(prefix='range-work-', dir=self.root) as directory:
                            work = Path(directory)
                            if index is None:
                                await progress('prepare', 0,
                                               len(op['confirmed'])+1)
                                index = await self.index(session, op, work/'playlist')
                                (work/'playlist').unlink(missing_ok=True)
                                if op['anchor'] is not None and (op['anchor'] != index.anchor or op['total'] != len(index)):
                                    raise hls.VideoError('Плейлист Twitch изменился. Продолжение небезопасно.')
                                op.update(anchor=index.anchor, total=len(index))
                                self.state.save(op)
                            output = work/'part.mp4'
                            async def preparing(end):
                                await progress('prepare', self.percent(index, end), len(op['confirmed'])+1)
                            await preparing(op['cursor'])
                            part = await parts.build(session, index, op['cursor'], work, output, ratio, lease,
                                                     budget.guard, preparing)
                            ratio = part.ratio
                            for path in work.iterdir():
                                if path != output:
                                    path.unlink()
                            budget.before_send(part.size)
                            await self.deliver(op, part, output, progress, caption, reply_markup,
                                               self.percent(index, part.next_cursor), budget.free)
                            output.unlink()
                        await self.settle(op, budget)
                    # Maintenance is allowed to take over between parts.
                    await asyncio.sleep(.25)
            with self.spool(clean=False):
                self.verify_checkpoint(op)
                if op['settle_free'] is not None:
                    await self.settle(op, Budget(self.root))
                self.state.save(None)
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
