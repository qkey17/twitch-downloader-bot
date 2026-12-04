import asyncio
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import TimedOut

from src import video_mini_app as ui
from src.maintenance import Coordinator
from src.twitch_api import video_hls as hls
from src.ui.vod_card_actions import vod_actions
from src.ui.ui_labels import CANCEL, DOWNLOAD_FRAGMENT
from src import video_fragments as video
from src.workers.worker_progress import cancel_keyboard

BASE = 'https://fixture.cloudfront.net/vod/playlist.m3u8'
MASTER = b'''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64002A,mp4a.40.2",RESOLUTION=1280x720,FRAME-RATE=30,VIDEO="chunked"
720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1000000,AVERAGE-BANDWIDTH=800000,CODECS="avc1.64002A,mp4a.40.2",RESOLUTION=640x360
360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=160000,CODECS="mp4a.40.2",VIDEO="audio_only"
audio.m3u8
'''
MEDIA = b'''#EXTM3U
#EXTINF:4.0,
old.ts
#EXTINF:4.0,
1-muted.ts
#EXTINF:4.0,
2.ts
#EXT-X-ENDLIST
'''


class PlaylistTests(unittest.TestCase):
    def test_only_compatible_available_qualities_and_size(self):
        options = hls.master_qualities(BASE, MASTER)
        self.assertEqual(['720p · 30 fps · исходное', '360p'], [q.label for q in options])
        self.assertEqual(100_000, options[1].estimate(1))

    def test_selection_preserves_muted_and_does_not_include_other_segments(self):
        clip = hls.select_clip(BASE, MEDIA, 5, 9)
        self.assertEqual((Decimal(4), Decimal(12)), (clip.start, clip.end))
        self.assertEqual((BASE.replace('playlist.m3u8', '1-muted.ts'), BASE.replace('playlist.m3u8','2.ts')),
                         clip.segments)

    def test_twitch_fmp4_vod_map_and_first_thirty_seconds(self):
        # Reduced playlist structure observed on the public Recrent VOD.
        media = (b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="init-0.mp4"\n'
                 + b''.join(f'#EXTINF:10.000,\n{i}.mp4\n'.encode() for i in range(4))
                 + b'#EXT-X-ENDLIST\n')
        clip = hls.select_clip(BASE, media, 0, 30)
        self.assertEqual((Decimal(0), Decimal(30)), (clip.start, clip.end))
        self.assertEqual(BASE.replace('playlist.m3u8', 'init-0.mp4'), clip.initialization)
        self.assertEqual(['0.mp4', '1.mp4', '2.mp4'], [url.rsplit('/', 1)[-1] for url in clip.segments])
        for invalid in (
            media.replace(b'URI="init-0.mp4"', b'URI="init-0.mp4",BYTERANGE="20@0"'),
            media.replace(b'init-0.mp4', b'http://localhost/init.mp4'),
            media.replace(b'1.mp4', b'#EXT-X-MAP:URI="alternate.mp4"\n1.mp4'),
            media.replace(b'1.mp4', b'#EXT-X-BYTERANGE:20@0\n1.mp4'),
            media.replace(b'1.mp4', b'#EXT-X-KEY:METHOD=AES-128\n1.mp4'),
            media.replace(b'1.mp4', b'#EXT-X-DISCONTINUITY\n1.mp4'),
            media.replace(b'1.mp4', b'#EXT-X-GAP\n1.mp4'),
            media.replace(b'1.mp4', b'1.ts'),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(hls.VideoError):
                hls.select_clip(BASE, invalid, 0, 30)

    def test_fmp4_map_changes_apply_only_to_selected_segments(self):
        media = b"""#EXTM3U
#EXT-X-MAP:URI="init-0.mp4"
#EXTINF:10,
0.mp4
#EXT-X-MAP:URI="./init-0.mp4"
#EXTINF:10,
1.mp4
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="init-2.mp4"
#EXT-X-DISCONTINUITY
#EXTINF:10,
2.mp4
#EXTINF:10,
3.mp4
#EXT-X-MAP:URI="init-4.mp4"
#EXTINF:10,
4.mp4
#EXT-X-ENDLIST
"""
        for start, end, map_name, bounds, names in (
            (0, 20, 'init-0.mp4', (0, 20), ['0.mp4', '1.mp4']),
            (20, 39, 'init-2.mp4', (20, 40), ['2.mp4', '3.mp4']),
            (28, 31, 'init-2.mp4', (20, 40), ['2.mp4', '3.mp4']),
            (41, 48, 'init-4.mp4', (40, 50), ['4.mp4']),
        ):
            with self.subTest(start=start, end=end):
                clip = hls.select_clip(BASE, media, start, end)
                self.assertTrue(clip.initialization.endswith('/' + map_name))
                self.assertEqual(bounds, (clip.start, clip.end))
                self.assertEqual(names, [url.rsplit('/', 1)[-1] for url in clip.segments])
        with self.assertRaisesRegex(hls.VideoError, 'разрыв'):
            hls.select_clip(BASE, media, 19, 21)
        with self.assertRaisesRegex(hls.VideoError, 'меняется карта'):
            hls.select_clip(BASE, media, 39, 41)
        # Unused maps are never requested. A selected byte range or unsafe URL
        # is still refused even when it appears late in the playlist.
        bad = media.replace(b'URI="init-4.mp4"', b'URI="init-4.mp4",BYTERANGE="20@0"')
        self.assertEqual(40, hls.select_clip(BASE, bad, 21, 40).end)
        with self.assertRaisesRegex(hls.VideoError, 'неподдерживаемую карту'):
            hls.select_clip(BASE, bad, 41, 48)
        bad = media.replace(b'init-4.mp4', b'http://localhost/init-4.mp4')
        with self.assertRaisesRegex(hls.VideoError, 'адрес видео'):
            hls.select_clip(BASE, bad, 41, 48)

    def test_unsupported_or_incomplete_data(self):
        for media in (MEDIA.replace(b'2.ts', b'http://localhost/fail.ts'),
                      MEDIA.replace(b'2.ts', b'#EXT-X-GAP\n2.ts'),
                      MEDIA.replace(b'2.ts', b'#EXT-X-KEY:METHOD=AES-128\n2.ts'),
                      MEDIA.replace(b'#EXT-X-ENDLIST', b'')):
            with self.assertRaises(hls.VideoError):
                hls.select_clip(BASE, media, 5, 9)


def context():
    bot = SimpleNamespace(id=99, token='fixture-token', local_mode=True,
                          edit_message_text=AsyncMock(), send_video=AsyncMock())
    app = SimpleNamespace(bot=bot, running=True, bot_data={})
    return SimpleNamespace(application=app, bot=bot, user_data={})


class CardTests(unittest.TestCase):
    def test_shared_action_preserves_message_actions_and_obeys_owner_and_live_state(self):
        ctx = context()
        ctx.application.bot_data[video.KEY] = object()
        ctx.application.bot_data[ui.KEY] = ui.MiniApp(ctx.application, 'https://example.org/vod-fragment/')
        fixtures = (
            ('fresh channel VOD', 'Создать', 'ui:vi:opaque:process', '123', None, True),
            ('fresh channel Back', 'Вернуться к списку', 'ui:vi:x:back', '123', None, True),
            ('ready offer', 'Открыть', 'ui:chat:open:opaque', None, None, False),
            ('ready result', 'Чат', 'ui:chat:open:opaque', '123', {'vod_id': '123', 'id': 'a'*32}, False),
            ('history summary', 'Далее', 'ui:histpage:2', None, None, False),
            ('history files', 'Назад', 'ui:history', None, {'vod_id': '123', 'id': 'b'*32}, False),
        )
        with patch('src.config.get_admin_user_id', return_value=7):
            for name, label, data, fragment_vod_id, ready, expected in fixtures:
                with self.subTest(surface=name):
                    nav = InlineKeyboardButton(label, callback_data=data)
                    markup = InlineKeyboardMarkup([[nav]])
                    shared = vod_actions(ctx, 7, 7, markup, fragment_vod_id=fragment_vod_id, ready=ready)
                    buttons = [b for row in shared.inline_keyboard for b in row]
                    self.assertIn(nav, buttons)
                    actions = [b for b in buttons if b.text == DOWNLOAD_FRAGMENT]
                    self.assertEqual(int(expected), len(actions))
                    if expected:
                        action = actions[0]
                        self.assertTrue(action.web_app.url.startswith('https://example.org/vod-fragment/?vod=123.'))
                        if data == 'ui:vi:x:back':
                            self.assertLess(buttons.index(action), buttons.index(nav))
                        else:
                            self.assertGreater(buttons.index(action), buttons.index(nav))
            for owner, chat, live in ((8, 8, False), (7, -100, False), (7, 7, True)):
                other = vod_actions(ctx, owner, chat, markup, fragment_vod_id='123', live=live)
                self.assertEqual(markup, other)
            ctx.user_data['download_ui'] = {'owner':7, 'chat':7, 'vod_id':'123', 'operation':'opaque'}
            for phase in ('waiting', 'running', 'cancelling'):
                with self.subTest(phase=phase):
                    ctx.user_data['download_ui']['phase'] = phase
                    rows = cancel_keyboard(ctx).inline_keyboard
                    self.assertEqual([[CANCEL]], [[button.text for button in row] for row in rows])
                    self.assertTrue(rows[0][0].callback_data.startswith('ui:pending_cancel'))
                    self.assertEqual(rows[0][0].text, ui.Progress(ctx.bot, 7, 'job', '', (0, 30))
                                     .keyboard.inline_keyboard[0][0].text)


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_retries_transient_status_and_rejects_missing_or_oversized_segment(self):
        import aiohttp
        from aiohttp import web
        seen = {}
        async def endpoint(req):
            name = req.match_info['name']
            seen[name] = seen.get(name, 0) + 1
            if name == 'missing':
                raise web.HTTPNotFound()
            if name == 'retry' and seen[name] == 1:
                raise web.HTTPServiceUnavailable()
            return web.Response(body=b'segment' if name != 'large' else b'x'*100)
        app = web.Application()
        app.router.add_get('/{name}', endpoint)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = runner.addresses[0][1]
        async with aiohttp.ClientSession() as session:
            with patch.object(hls.asyncio, 'sleep', AsyncMock()):
                self.assertEqual(b'segment', await hls._fetch(session, f'http://127.0.0.1:{port}/retry', 20))
            for name in ('missing','large'):
                with self.assertRaises(hls.VideoError):
                    await hls._fetch(session, f'http://127.0.0.1:{port}/{name}', 20)
        self.assertEqual({'retry':2, 'missing':1, 'large':1},seen)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = context()
        self.root = Path(self.temp.name)
        self.manager = video.VideoJobs(self.ctx.application, self.root)
        self.ctx.application.bot_data[video.KEY] = self.manager
        self.owner = patch('src.config.get_admin_user_id', return_value=7)
        self.owner.start()
        self.addCleanup(self.owner.stop)
        reserve = patch.object(video, 'RESERVE', 0)
        reserve.start()
        self.addCleanup(reserve.stop)

    async def test_uncertain_delivery_is_attempted_once_and_stream_is_closed_before_cleanup(self):
        async def pretend_mux(_session, _clip, output, _progress, **_):
            output.write_bytes(b'video fixture')
        async def send(**kw):
            self.assertTrue(Path(kw['video'].input_file_content.name).exists())
            self.assertIsInstance(kw['video'], InputFile)
            self.assertTrue(kw['supports_streaming'])
            self.assertEqual('<b>4–12</b>', kw['caption'])
            self.assertEqual('HTML', kw['parse_mode'])
            self.assertFalse(self.manager.cancel(asyncio.current_task()))
            raise TimedOut()
        self.ctx.bot.send_video.side_effect = send
        clip = hls.Clip(Decimal(4),Decimal(12),('https://fixture.cloudfront.net/segment.ts',))
        with patch.object(hls,'get_clip',AsyncMock(return_value=clip)), \
             patch.object(video,'mux',side_effect=pretend_mux), \
             patch.object(video,'verify_mp4',AsyncMock(return_value=(1280,720))):
            result = await self.manager.start(7,7,(5,9),hls.Quality('720p',8,BASE),AsyncMock(),
                                              caption=lambda start,end: f'<b>{start}–{end}</b>')
        self.assertIn('подтвердить', result)
        self.ctx.bot.send_video.assert_awaited_once()
        self.assertFalse(list(self.root.glob('*.mp4')))

    async def test_actual_oversize_file_is_not_sent_even_with_low_estimate(self):
        async def make_file(_session, _clip, output, _progress, **_):
            output.write_bytes(b'larger than eight bytes')
        clip = hls.Clip(Decimal(0), Decimal(4), ('https://fixture.cloudfront.net/segment.ts',))
        with patch.object(hls,'MAX_VIDEO_BYTES',8), patch.object(hls,'get_clip',AsyncMock(return_value=clip)), \
             patch.object(video,'mux',side_effect=make_file), \
             patch.object(video,'verify_mp4',AsyncMock(return_value=(1280,720))):
            result = await self.manager.start(7,7,(0,4),hls.Quality('720p',8,BASE),AsyncMock())
        self.assertIn('слишком большой',result)
        self.ctx.bot.send_video.assert_not_awaited()
        self.assertFalse(list(self.root.glob('*.mp4')))

    async def test_disk_cap_and_stale_spool_recovery(self):
        stale=self.root/'fragment-abcdefgh.mp4'
        stale.write_bytes(b'old')
        with self.manager.spool():
            self.assertFalse(stale.exists())
        with patch('src.video_fragments.shutil.disk_usage', return_value=SimpleNamespace(free=0)), \
             patch.object(video, 'RESERVE', 1):
            outcome = await self.manager.start(7,7,(0,4),hls.Quality('720p',8,BASE),AsyncMock())
        self.assertIn('места', outcome)
        self.ctx.bot.send_video.assert_not_called()
        stale.write_bytes(b'large')
        with patch.object(hls,'MAX_VIDEO_BYTES',1), self.assertRaisesRegex(hls.VideoError,'больш'):
            video.check_space(self.root, stale)

    async def test_owner_admission_maintenance_and_shutdown(self):
        hold=asyncio.Event()
        async def wait_for_cancel(*_):
            await hold.wait()
        with patch.object(hls,'get_clip',side_effect=wait_for_cancel):
            with self.assertRaises(hls.VideoError):
                self.manager.start(8,8,(0,4),hls.Quality('720p',8,BASE),AsyncMock())
            job=self.manager.start(7,7,(0,4),hls.Quality('720p',8,BASE),AsyncMock())
            with self.assertRaises(hls.VideoError):
                self.manager.start(7,7,(0,4),hls.Quality('720p',8,BASE),AsyncMock())
            gate=Coordinator(self.ctx.application, AsyncMock(), AsyncMock())
            self.assertEqual('busy', (await gate.command('prepare','a'*32, object()))['status'])
            await asyncio.sleep(0)
            await self.manager.close()
            self.assertTrue(job.done())
            self.assertFalse(self.manager.active)
            with self.assertRaises(hls.VideoError):
                self.manager.start(7,7,(0,4),hls.Quality('720p',8,BASE),AsyncMock())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe needed')
    async def test_real_fmp4_remux_streams_map_and_only_selected_media(self):
        playlist = self.root / 'source.m3u8'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=25',
                        '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '6', '-c:v', 'libx264',
                        '-g', '50', '-sc_threshold', '0', '-c:a', 'aac', '-f', 'hls', '-hls_segment_type',
                        'fmp4', '-hls_playlist_type', 'vod', '-hls_time', '2', playlist.name],
                       check=True, timeout=25, cwd=self.root)

        async def segment(_session, url):
            return (self.root / url.rsplit('/', 1)[-1]).read_bytes()

        other = self.root / 'other.m3u8'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=128x72:r=25',
                        '-f', 'lavfi', '-i', 'sine=frequency=660', '-t', '6', '-c:v', 'libx264',
                        '-g', '50', '-sc_threshold', '0', '-c:a', 'aac', '-f', 'hls', '-hls_segment_type',
                        'fmp4', '-hls_fmp4_init_filename', 'alternate.mp4', '-hls_playlist_type', 'vod',
                        '-hls_time', '2', other.name], check=True, timeout=25, cwd=self.root)
        combined = playlist.read_bytes().split(b'#EXT-X-ENDLIST')[0].rstrip()
        suffix = other.read_bytes().split(b'#EXT-X-MAP:', 1)[1]
        combined += b'\n#EXT-X-DISCONTINUITY\n#EXT-X-MAP:' + suffix
        cases = (
            (0, 3, ['init.mp4', 'source0.m4s', 'source1.m4s'], (160, 90)),
            (3, 5, ['init.mp4', 'source1.m4s', 'source2.m4s'], (160, 90)),
            (6, 9, ['alternate.mp4', 'other0.m4s', 'other1.m4s'], (128, 72)),
            (9, 11, ['alternate.mp4', 'other1.m4s', 'other2.m4s'], (128, 72)),
        )
        for start, end, names, dimensions in cases:
            with self.subTest(start=start, end=end):
                clip = hls.select_clip(BASE, combined, start, end)
                output = self.root / 'clip.mp4'
                output.touch()
                with patch.object(hls, 'get_segment', side_effect=segment) as fetch:
                    await video.mux(None, clip, output, AsyncMock())
                self.assertEqual(names, [call.args[1].rsplit('/', 1)[-1] for call in fetch.await_args_list])
                self.assertEqual(dimensions, await video.verify_mp4(output, clip))
                subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(output), '-f', 'null', '-'],
                               check=True, timeout=20)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe needed')
    async def test_real_ffmpeg_remux_from_selected_synthetic_segments_and_cancel(self):
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x90:r=25','-f','lavfi',
                        '-i','sine=frequency=440','-t','6','-c:v','libx264','-preset','ultrafast',
                        '-g','50','-sc_threshold','0','-c:a','aac','-f','hls','-hls_playlist_type','vod',
                        '-hls_time','2',str(self.root/'source.m3u8')], check=True, timeout=25)
        clip=hls.select_clip(BASE,(self.root/'source.m3u8').read_bytes(),3,5)
        output=self.root/'clip.mp4'
        output.touch()
        async def segment(_session,url):
            return (self.root/url.rsplit('/',1)[-1]).read_bytes()
        progress=AsyncMock()
        with patch.object(hls,'get_segment',side_effect=segment) as fetch:
            await video.mux(None,clip,output,progress)
        self.assertEqual(['source1.ts','source2.ts'],[u.args[1].rsplit('/',1)[-1] for u in fetch.await_args_list])
        self.assertEqual((160,90),await video.verify_mp4(output,clip))
        subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(output),'-f','null','-'],check=True,timeout=20)
        self.assertEqual(('prepare',100),progress.await_args.args)
        future=asyncio.Event()
        async def blocked(_session,_url):
            future.set()
            await asyncio.Future()
        with patch.object(hls,'get_segment',side_effect=blocked):
            task=asyncio.create_task(video.mux(None,clip,output,AsyncMock()))
            await asyncio.wait_for(future.wait(),5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task,5)
