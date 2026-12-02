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

from src.handlers import handlers_video as ui
from src.maintenance import Coordinator
from src.twitch_api import video_hls as hls
from src.ui.vod_card_actions import vod_actions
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
    def test_bounds_and_input(self):
        for delimiter in ('—', '-'):
            self.assertEqual((15000, 15300), hls.parse_interval(f'04:10:00 {delimiter} 04:15:00'))
        for value in ('01:60:04-02:00:00', '00:00:02-00:00:01', '00:00:00-00:10:01', 'bad'):
            with self.subTest(value=value), self.assertRaises(hls.VideoError):
                hls.parse_interval(value)

    def test_only_compatible_available_qualities_and_size(self):
        options = hls.master_qualities(BASE, MASTER)
        self.assertEqual(['720p · 30 fps · исходное', '360p'], [q.label for q in options])
        self.assertEqual(100_000, options[1].estimate(1))

    def test_selection_preserves_muted_and_does_not_include_other_segments(self):
        clip = hls.select_clip(BASE, MEDIA, 5, 9)
        self.assertEqual((Decimal(4), Decimal(12)), (clip.start, clip.end))
        self.assertEqual((BASE.replace('playlist.m3u8', '1-muted.ts'), BASE.replace('playlist.m3u8','2.ts')),
                         clip.segments)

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
        fixtures = (
            ('fresh channel VOD', 'Создать', 'ui:vi:opaque:process', None),
            ('ready offer', 'Открыть', 'ui:chat:open:opaque', None),
            ('ready result', 'Чат', 'ui:chat:open:opaque', {'vod_id': '123', 'id': 'a'*32}),
            ('history summary', 'Далее', 'ui:histpage:2', None),
            ('history files', 'Назад', 'ui:history', {'vod_id': '123', 'id': 'b'*32}),
        )
        with patch('src.config.get_admin_user_id', return_value=7):
            for name, label, data, ready in fixtures:
                with self.subTest(surface=name):
                    nav = InlineKeyboardButton(label, callback_data=data)
                    markup = InlineKeyboardMarkup([[nav]])
                    shared = vod_actions(ctx, 7, 7, markup, vod_id='123', ready=ready)
                    buttons = [b for row in shared.inline_keyboard for b in row]
                    self.assertIn(nav, buttons)
                    self.assertEqual(ui.LABEL, buttons[-1].text)
                    self.assertLessEqual(len(buttons[-1].callback_data.encode()), 64)
                    for args in ((8, 8, False), (7, -100, False), (7, 7, True)):
                        other = vod_actions(ctx, args[0], args[1], markup, vod_id='123', live=args[2])
                        self.assertEqual(markup, other)
            ctx.user_data['download_ui'] = {'owner':7, 'chat':7, 'vod_id':'123', 'operation':'opaque'}
            self.assertEqual(ui.LABEL, cancel_keyboard(ctx).inline_keyboard[-1][0].text)


class DialogTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_open_button_rejects_foreign_or_detached_callback(self):
        ctx = context()
        ctx.application.bot_data[video.KEY] = SimpleNamespace(active=False)
        message = SimpleNamespace(chat_id=7, message_id=1, from_user=SimpleNamespace(id=99),
                                  reply_text=AsyncMock(return_value=SimpleNamespace(message_id=2)))
        actor = SimpleNamespace(id=8)
        chat = SimpleNamespace(type='private', id=7)
        with patch('src.config.get_admin_user_id', return_value=7):
            action = ui.button(ctx, 7, 7, '123')
            query = SimpleNamespace(message=message, data=action.callback_data, answer=AsyncMock())
            update = SimpleNamespace(callback_query=query,effective_user=actor,effective_chat=chat)
            message.reply_markup = InlineKeyboardMarkup([[action]])
            await ui.video_callback(update,ctx)
            actor.id = 7
            message.reply_markup = None
            await ui.video_callback(update,ctx)
            message.reply_text.assert_not_awaited()
            message.reply_markup = InlineKeyboardMarkup([[action]])
            await ui.video_callback(update,ctx)
            message.reply_text.assert_awaited_once()
            self.assertEqual(2,ctx.application.bot_data[ui._DIALOG].message)

    async def test_authorization_fails_closed_for_incomplete_identity_and_keeps_normal_routing(self):
        from src.handlers.handlers_input import text_input
        ctx = context()
        ctx.application.bot_data[video.KEY] = object()
        cases = (
            (SimpleNamespace(type='private'), SimpleNamespace(id=7)),
            (SimpleNamespace(type='private', id=7), SimpleNamespace()),
            (SimpleNamespace(type='private', id=True), SimpleNamespace(id=7)),
            (SimpleNamespace(type='private', id=8), SimpleNamespace(id=7)),
            (SimpleNamespace(type='group', id=7), SimpleNamespace(id=7)),
        )
        with patch('src.config.get_admin_user_id', return_value=7):
            for chat, user in cases:
                update = SimpleNamespace(effective_chat=chat, effective_user=user)
                self.assertFalse(ui._authorized(update, ctx))

            # Missing identity makes the video consumer decline the update; the
            # existing ordinary-text route still handles it without raising.
            message = SimpleNamespace(text='not a VOD or channel', reply_text=AsyncMock())
            update = SimpleNamespace(message=message, effective_chat=cases[0][0],
                                     effective_user=SimpleNamespace(id=7))
            await text_input(update, ctx)
            message.reply_text.assert_awaited_once()
            self.assertIn('Не удалось распознать', message.reply_text.await_args.args[0])

            # A correctly identified owner's interval remains in the video UI.
            state = ui.Dialog('123', 7, 'a'*16, float('inf'), message=10)
            ctx.application.bot_data[ui._DIALOG] = state
            good = SimpleNamespace(message=SimpleNamespace(text='00:00:05 - 00:00:09', reply_text=AsyncMock()),
                                   effective_user=SimpleNamespace(id=7),
                                   effective_chat=SimpleNamespace(type='private', id=7))
            menu = hls.master_qualities(BASE, MASTER)
            with patch.object(hls, 'qualities', AsyncMock(return_value=(10, menu))):
                self.assertTrue(await ui.consume_interval(good, ctx))
            self.assertEqual('choose', state.phase)

    async def test_interval_reaches_real_quality_menu_and_keeps_choice_in_dialog(self):
        ctx = context()
        ctx.application.bot_data[video.KEY] = object()
        state = ui.Dialog('123', 7, 'a'*16, float('inf'), message=10)
        ctx.application.bot_data[ui._DIALOG] = state
        message = SimpleNamespace(text='00:00:05 - 00:00:09', reply_text=AsyncMock())
        update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7),
                                 effective_chat=SimpleNamespace(type='private', id=7))
        menu = hls.master_qualities(BASE, MASTER)
        with patch('src.config.get_admin_user_id', return_value=7), \
             patch.object(hls, 'qualities', AsyncMock(return_value=(8, menu))):
            self.assertTrue(await ui.consume_interval(update, ctx))
            self.assertEqual('input', state.phase)
            self.assertIn('длительность', message.reply_text.await_args.args[0])
        with patch('src.config.get_admin_user_id', return_value=7), \
             patch.object(hls, 'qualities', AsyncMock(return_value=(10, menu))):
            self.assertTrue(await ui.consume_interval(update, ctx))
        self.assertEqual('choose', state.phase)
        self.assertEqual((5,9), state.interval)
        self.assertIn('360p', ctx.bot.edit_message_text.await_args.kwargs['reply_markup'].inline_keyboard[1][0].text)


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
            raise TimedOut()
        self.ctx.bot.send_video.side_effect = send
        clip = hls.Clip(Decimal(4),Decimal(12),('https://fixture.cloudfront.net/segment.ts',))
        with patch.object(hls,'get_clip',AsyncMock(return_value=clip)), \
             patch.object(video,'mux',side_effect=pretend_mux), \
             patch.object(video,'verify_mp4',AsyncMock(return_value=(1280,720))):
            result = await self.manager.start(7,7,(5,9),hls.Quality('720p',8,BASE),AsyncMock())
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
