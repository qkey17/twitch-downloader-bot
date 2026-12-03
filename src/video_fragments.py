"""One owner-only video operation, independent of the chat scheduler."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import aiohttp

from telegram import InputFile
from telegram.error import TelegramError

from src import config
from src.file_lock import try_lock_file
from src.maintenance import admission_closed
from src.twitch_api import video_hls as hls
from src.vod_start_guard import start_guard

KEY = 'tdb_video_fragments'
RESERVE = 12 * 1024**3
SENT = 'Видео отправлено.'
CANCELLED = 'Подготовка видео отменена.'
_DEADLINE = 900
_SPOOL_FILE = re.compile(r'fragment-[a-z0-9_]{8}\.mp4')


def available(app, owner, chat):
    return (type(owner) is int and owner == chat and config.get_admin_user_id() == owner
            and getattr(getattr(app, 'bot', None), 'local_mode', False) is True
            and service(app) is not None)


def service(app):
    return getattr(app, 'bot_data', {}).get(KEY)


def setup(app):
    value = os.getenv('TCD_VIDEO_SPOOL_DIR')
    if value and app.bot.local_mode:
        root = Path(value)
        try:
            # Dedicated private directory, disjoint from work data and backup roots.
            protected = [config.PROJECT_ROOT, Path.home() / 'tdb-backups',
                         Path.home() / 'tdb-offsite', config.PUBLIC_HTML_DIR, config.SPOOL_DIR, config.OUT_DIR]
            if (not root.is_absolute() or root.resolve() != root or root == Path.home()
                    or any(root.is_relative_to(p) or p.is_relative_to(root)
                           for p in (Path(v).resolve() for v in protected if v))):
                raise OSError()
            info = root.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
                raise OSError()
            if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
                raise OSError()
            manager = VideoJobs(app, root)
            with manager.spool():
                pass  # Recover stale files under the same exclusive lease used by jobs.
        except (OSError, AttributeError, ValueError, hls.VideoError):
            import logging
            logging.getLogger(__name__).warning('Video fragments unavailable: check dedicated spool and FFmpeg')
        else:
            app.bot_data[KEY] = manager


async def stop(app):
    manager = service(app)
    if manager is not None:
        await manager.close()


def check_space(root, output=None, expected=0):
    if shutil.disk_usage(root).free < RESERVE + expected:
        raise hls.VideoError('Недостаточно свободного места для видео.')
    if output is not None and output.stat().st_size > hls.MAX_VIDEO_BYTES:
        raise hls.VideoError('Файл слишком большой. Выберите меньший интервал или качество.')


async def _terminate(process):
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            process.kill()
            await process.wait()


async def _spawn(*args, **kwargs):
    # Wait for ownership even when cancellation lands during process creation.
    env = {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'WINDIR') if key in os.environ}
    task = asyncio.create_task(asyncio.create_subprocess_exec(*args, env=env, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        process = await task
        await _terminate(process)
        raise


async def mux(session, clip, output, progress, *, lease=None):
    subprocess_options = {'pass_fds': (lease,)} if lease is not None and os.name == 'posix' else {}
    input_format = 'mov' if clip.initialization else 'mpegts'
    proc = await _spawn('ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-xerror',
                        '-protocol_whitelist', 'pipe', '-f', input_format, '-i', 'pipe:0',
                        '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy', '-movflags', '+faststart',
                        '-fs', str(hls.MAX_VIDEO_BYTES + 1), '-y', str(output), stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        **subprocess_options)

    async def feed(url):
        data = await hls.get_segment(session, url)
        for offset in range(0, len(data), 128 * 1024):
            proc.stdin.write(memoryview(data)[offset:offset+128*1024])
            await proc.stdin.drain()

    async def transfer():
        if clip.initialization:
            await feed(clip.initialization)
        for index, url in enumerate(clip.segments, start=1):
            await feed(url)
            await progress('prepare', index * 100 // len(clip.segments))
        proc.stdin.close()
        if await proc.wait() != 0:
            raise hls.VideoError('Не удалось собрать цельный MP4.')

    task = asyncio.create_task(transfer())
    try:
        while not task.done():
            check_space(output.parent, output)
            await asyncio.wait({task}, timeout=0.5)
        await task
    except (BrokenPipeError, ConnectionResetError):
        check_space(output.parent, output)
        raise hls.VideoError('Не удалось собрать цельный MP4.') from None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _terminate(proc)
    check_space(output.parent, output)


async def verify_mp4(path, clip, *, lease=None):
    subprocess_options = {'pass_fds': (lease,)} if lease is not None and os.name == 'posix' else {}
    probe = await _spawn('ffprobe', '-v', 'error', '-select_streams', 'v:0', '-read_intervals', '%+#1',
                         '-show_entries', 'packet=flags:stream=codec_name,width,height:format=duration',
                         '-of', 'json', str(path), stdout=asyncio.subprocess.PIPE,
                         stderr=asyncio.subprocess.DEVNULL, **subprocess_options)
    try:
        async with asyncio.timeout(10):
            raw, _ = await probe.communicate()
    finally:
        await _terminate(probe)
    try:
        result = json.loads(raw)
        stream = result['streams'][0]
        if (probe.returncode or stream['codec_name'] != 'h264' or 'K' not in result['packets'][0]['flags']
                or not abs(float(result['format']['duration']) - float(clip.end - clip.start)) <= 2
                or not (path.stat().st_size > 0 and stream['width'] > 0 and stream['height'] > 0)):
            raise ValueError()
    except (IndexError, KeyError, ValueError, TypeError):
        raise hls.VideoError('MP4 не прошёл проверку полноты и начала воспроизведения.') from None
    return stream['width'], stream['height']


class VideoJobs:
    def __init__(self, app, root):
        self.app = app
        self.root = root
        self.task = None
        self.sending = False
        self.closing = False

    @property
    def active(self):
        return self.task is not None and not self.task.done()

    @contextmanager
    def spool(self):
        path = self.root / '.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'r+b') as lock:
            info = os.fstat(fd)
            uid = self.root.stat().st_uid
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
                raise OSError('Unsafe video spool lock')
            if not try_lock_file(lock):
                raise hls.VideoError('Подготовка видео уже выполняется.')
            for path in self.root.iterdir():
                if _SPOOL_FILE.fullmatch(path.name):
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
                        raise OSError('Unsafe video artifact in spool')
                    path.unlink()
            yield fd

    def start(self, owner, chat, interval, quality, progress, *, caption=None, reply_markup=None):
        if (not available(self.app, owner, chat) or self.closing or not self.app.running
                or admission_closed(self.app)):
            raise hls.VideoError('Подготовка видео временно недоступна.')
        if self.active:
            raise hls.VideoError('Дождитесь завершения текущей видеозадачи.')
        if not 0 <= interval[0] < interval[1] <= interval[0] + hls.MAX_INTERVAL:
            raise hls.VideoError('Недопустимый интервал.')
        with start_guard(check_resources=False) as allowed:
            if not allowed:
                raise hls.VideoError('Сейчас проводится обслуживание. Повторите запрос позже.')
            self.task = asyncio.create_task(
                self._run(chat, interval, quality, progress, caption=caption, reply_markup=reply_markup),
                name='tdb-video-fragment',
            )
        return self.task

    def cancel(self, task):
        if self.active and task is self.task and not task.cancelling() and not self.sending:
            return task.cancel()
        return False

    async def close(self):
        self.closing = True
        if self.active:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self, chat, interval, quality, progress, *, caption=None, reply_markup=None):
        output = None
        try:
            with self.spool() as lease:
                try:
                    async with asyncio.timeout(_DEADLINE):
                        check_space(self.root, expected=quality.estimate(interval[1] - interval[0]))
                        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                            clip = await hls.get_clip(session, quality, *interval)
                            estimate = quality.estimate(clip.end - clip.start)
                            if estimate > hls.MAX_VIDEO_BYTES:
                                raise hls.VideoError('Видео слишком большое. Выберите меньший интервал или качество.')
                            check_space(self.root, expected=estimate)
                            fd, name = tempfile.mkstemp(prefix='fragment-', suffix='.mp4', dir=self.root)
                            os.close(fd)
                            output = Path(name)
                            await mux(session, clip, output, progress, lease=lease)
                        width, height = await verify_mp4(output, clip, lease=lease)
                        # Local API owns a separate multipart copy until upload settles.
                        size = output.stat().st_size
                        check_space(self.root, output, expected=size)
                        if os.name == 'posix':
                            check_space(Path('/var/lib'), expected=size)
                        self.sending = True
                        await progress('send', None)
                        # Local API sees multipart bytes, never this path. After HTTPX
                        # unwinds it can only retain its own managed copy.
                        with output.open('rb') as stream:
                            await self.app.bot.send_video(
                                chat_id=chat, video=InputFile(stream, filename='Фрагмент VOD.mp4', read_file_handle=False),
                                supports_streaming=True, width=width, height=height,
                                duration=round(clip.end - clip.start),
                                caption=caption(clip.start, clip.end) if caption else None,
                                parse_mode='HTML', reply_markup=reply_markup,
                                connect_timeout=5, pool_timeout=5, write_timeout=90, read_timeout=360,
                            )
                    return SENT
                finally:
                    if output is not None:
                        output.unlink(missing_ok=True)
        except asyncio.CancelledError:
            return ('Отправка прервана. Проверьте чат перед повторной попыткой.'
                    if self.sending else CANCELLED)
        except TelegramError:
            return 'Не удалось подтвердить отправку. Проверьте чат перед повторной попыткой.'
        except hls.VideoError as exc:
            return str(exc)
        except (OSError, TimeoutError):
            return ('Не удалось подтвердить отправку. Проверьте чат перед повторной попыткой.'
                    if self.sending else 'Подготовка видео не завершилась.')
        finally:
            self.sending = False
