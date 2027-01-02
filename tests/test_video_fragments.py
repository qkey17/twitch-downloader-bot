import asyncio
import hashlib
import json
from dataclasses import replace
from io import BytesIO
import os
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

from src import video_mini_app as ui, video_timing
from src.maintenance import Coordinator
from src.twitch_api import video_hls as hls, vodvod
from test_vodvod import fixture_identity, fixture_manifest, fixture_row
from test_delegated_admin import isolated_privileges
from src.database import db_privileges
from src.ui.vod_card_actions import vod_actions
from src.ui.ui_labels import CANCEL, DOWNLOAD_FRAGMENT
from src import video_fragments as video, video_range_index as timeline, video_range_parts as parts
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

LIVE_HEADER = b'''#EXTM3U
#EXT-X-PLAYLIST-TYPE:EVENT
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-TWITCH-ELAPSED-SECS:0.000
'''


def live_manifest(count=3, *, suffix='', final=False, fmp4=False):
    media = [LIVE_HEADER]
    if fmp4:
        media.append(f'#EXT-X-MAP:URI="init.mp4{suffix}"\n'.encode())
    extension = 'm4s' if fmp4 else 'ts'
    media.extend(f'#EXTINF:4,\n{i}.{extension}{suffix}\n'.encode() for i in range(count))
    return b''.join(media) + (b'#EXT-X-ENDLIST\n' if final else b'')


class LiveIndexTests(unittest.TestCase):
    def test_only_frozen_range_matters_after_growth_auth_and_finalization(self):
        for fmp4 in (False, True):
            with self.subTest(fmp4=fmp4):
                original = live_manifest(suffix='?token=old', fmp4=fmp4)
                frozen = timeline.parse(BytesIO(original), BASE, 1, 12, 12, live=True)
                self.assertEqual(12, timeline.parse(BytesIO(original), BASE, 0, None, 0, live=True))
                for final in (False, True):
                    updated = live_manifest(5, suffix='?token=new', final=final, fmp4=fmp4)
                    rebuilt = timeline.parse(BytesIO(updated), BASE, 1, 12, 20, live=True)
                    self.assertEqual((3, frozen.anchor), (len(rebuilt), rebuilt.anchor))
                    self.assertIn('?token=new', rebuilt[2].url)
                    self.assertEqual(12 * timeline.SECOND, rebuilt[2].end)
                    if fmp4:
                        self.assertIn('init.mp4?token=new', rebuilt[2].initialization)

    def test_refuses_unanchored_sliding_missing_and_unavailable_ranges(self):
        source = live_manifest()
        for bad in (source.replace(b'MEDIA-SEQUENCE:0', b'MEDIA-SEQUENCE:1'),
                    source.replace(b'ELAPSED-SECS:0.000', b'ELAPSED-SECS:4.000'),
                    source.replace(b'#EXT-X-MEDIA-SEQUENCE:0\n', b''),
                    source.replace(b'#EXT-X-PLAYLIST-TYPE:EVENT\n', b''),
                    source.replace(b'#EXTINF:4,\n1.ts\n', b''),
                    source.replace(b'#EXTINF:4,\n1.ts', b'#EXT-X-GAP\n#EXTINF:4,\n1.ts')):
            with self.subTest(manifest=bad), self.assertRaises(hls.VideoError):
                timeline.parse(BytesIO(bad), BASE, 0, 12, 12, live=True)

    def test_identifies_replaced_rows_maps_timing_and_discontinuities(self):
        source = live_manifest(fmp4=True)
        anchor = timeline.parse(BytesIO(source), BASE, 4, 8, 12, live=True).anchor
        for changed in (source.replace(b'1.m4s', b'other.m4s'),
                        source.replace(b'init.mp4', b'new.mp4'),
                        source.replace(b'4,\n0.m4s', b'3.5,\n0.m4s'),
                        source.replace(b'#EXTINF:4,\n1.m4s', b'#EXT-X-DISCONTINUITY\n#EXTINF:4,\n1.m4s')):
            with self.subTest(manifest=changed):
                self.assertNotEqual(anchor, timeline.parse(BytesIO(changed), BASE, 4, 8, 12, live=True).anchor)


class PipelineBudgetTests(unittest.TestCase):
    def test_overlap_requires_shared_disk_full_reservation_and_memory(self):
        budget = object.__new__(video.Budget)
        budget.baseline = 0
        budget.html_pending = 0
        budget.disks = (Path('spool'),)
        with (patch.object(video, 'LOCAL_API_ROOT', Mock(is_dir=Mock(return_value=True))),
              patch.object(video, 'check_space') as space, patch.object(budget, 'memory') as memory):
            outgoing = (video.WORK - video._OVERLAP_WORK) // 3
            self.assertTrue(budget.can_overlap(outgoing))
            space.assert_called_once_with(budget.disks[0], 2 * outgoing + video._OVERLAP_WORK)
            memory.assert_called_once_with(350)
            budget.html_pending = 64 * video.MIB
            self.assertTrue(budget.can_overlap(outgoing))
            space.assert_called_with(budget.disks[0], 2 * outgoing + video._OVERLAP_WORK + budget.html_pending)
            self.assertFalse(budget.can_overlap(outgoing + 1))
            memory.side_effect = hls.VideoError('memory')
            self.assertFalse(budget.can_overlap(outgoing))
            budget.disks = (Path('spool'), Path('api'))
            self.assertFalse(budget.can_overlap(outgoing))

    def test_full_sized_upload_leaves_only_a_partial_window(self):
        budget = object.__new__(video.Budget)
        budget.baseline = 0
        budget.html_pending = 0
        budget.disks = (Path('spool'),)
        outgoing = 1968 * video.MIB
        free = video.RESERVE + video.WORK - outgoing
        with (patch.object(video, 'LOCAL_API_ROOT', Mock(is_dir=Mock(return_value=True))),
              patch.object(video.shutil, 'disk_usage', return_value=SimpleNamespace(free=free)),
              patch.object(budget, 'memory')):
            self.assertFalse(budget.can_overlap(outgoing))
            window = budget.partial_window(outgoing)
            self.assertEqual(752 * video.MIB, window)
            self.assertEqual(video.WORK, window + 3*outgoing + 512*video.MIB)
            budget.html_pending = 64 * video.MIB
            self.assertEqual(window - budget.html_pending, budget.partial_window(outgoing))
            budget.disks = (Path('spool'), Path('api'))
            self.assertEqual(0, budget.partial_window(outgoing))

    def test_only_own_stable_allocation_can_be_credited(self):
        budget = object.__new__(video.Budget)
        budget.disks = (Path('spool'), Path('api'))
        with patch.object(video.shutil, 'disk_usage', return_value=SimpleNamespace(free=100)):
            goal = 100 + video._DISK_TOLERANCE
            self.assertFalse(budget.released([goal+7, goal]))
            self.assertTrue(budget.released([goal+7, goal], 7))
            self.assertFalse(budget.released([goal+7, goal+1], 7))


class PlaylistTests(unittest.TestCase):
    def test_only_compatible_available_qualities_and_size(self):
        options = hls.master_qualities(BASE, MASTER)
        self.assertEqual(['720p · 30 fps · исходное', '360p'], [q.label for q in options])
        self.assertEqual(100_000, options[1].estimate(1))
        self.assertEqual([30, 60], [q.fps for q in options])

    def test_mid_range_preserves_muted_and_anchor_ignores_reissued_signatures(self):
        first = timeline.parse(BytesIO(MEDIA), BASE, 5, 9, 12)
        self.assertEqual((4*timeline.SECOND, 12*timeline.SECOND), (first[0].start, first[1].end))
        self.assertTrue(first[0].url.endswith('1-muted.ts'))
        fresh = timeline.parse(BytesIO(MEDIA.replace(b'.ts', b'.ts?token=rotated')), BASE, 5, 9, 12)
        self.assertEqual(first.anchor, fresh.anchor)
        changed = timeline.parse(BytesIO(MEDIA.replace(b'1-muted', b'original')), BASE, 5, 9, 12)
        self.assertNotEqual(first.anchor, changed.anchor)

    def test_two_minute_selection_can_include_both_boundary_segments(self):
        for start, lengths, expected in (
            (5, [8] + [10] * 11 + [5, 8], (5, 6)),
            (1, [8] + [10] * 11 + [5], (1, 2)),
        ):
            with self.subTest(start=start):
                stop = start + 120
                manifest = '#EXTM3U\n' + ''.join(
                    f'#EXTINF:{length},\n{index}.ts\n' for index, length in enumerate(lengths))
                playlist = timeline.parse(
                    BytesIO((manifest + '#EXT-X-ENDLIST\n').encode()), BASE, start, stop, sum(lengths))
                leading = start - playlist[0].start // timeline.SECOND
                trailing = playlist[len(playlist) - 1].end // timeline.SECOND - stop
                self.assertEqual(expected, (leading, trailing))
                self.assertLessEqual(max(leading, trailing), video.EDGE_SECONDS)

    def test_full_range_above_old_limit_and_bounded_index(self):
        long = b'#EXTM3U\n' + b''.join(f'#EXTINF:2,\n{i}.ts\n'.encode() for i in range(1201)) + b'#EXT-X-ENDLIST\n'
        index = timeline.parse(BytesIO(long), BASE, 0, 2402, 2402)
        self.assertEqual(1201, len(index))
        self.assertEqual(2402*timeline.SECOND, index[1200].end)
        for limit, value in (('MAX_ROWS', 100), ('MAX_INDEX', 256*1024+100)):
            with patch.object(timeline, limit, value), self.assertRaises(hls.VideoError):
                timeline.parse(BytesIO(long), BASE, 0, 2402, 2402)

    def test_fmp4_repeated_map_and_discontinuity_are_indexed(self):
        media = b"""#EXTM3U
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4,
0.m4s
#EXT-X-MAP:URI="./init.mp4"
#EXTINF:4,
1.m4s
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="new.mp4"
#EXTINF:4,
2.m4s
#EXT-X-ENDLIST
"""
        index = timeline.parse(BytesIO(media), BASE, 0, 12, 12)
        self.assertEqual(index[0].initialization, index[1].initialization)
        self.assertEqual(timeline.DISCONTINUITY, index[2].flags)
        self.assertTrue(index[2].initialization.endswith('/new.mp4'))
        for invalid in (
            media.replace(b'init.mp4', b'http://localhost/init.mp4'),
            media.replace(b'1.m4s', b'#EXT-X-BYTERANGE:20@0\\n1.m4s'),
            media.replace(b'1.m4s', b'#EXT-X-KEY:METHOD=AES-128\\n1.m4s'),
            media.replace(b'#EXT-X-ENDLIST', b''),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(hls.VideoError):
                timeline.parse(BytesIO(invalid), BASE, 0, 12, 12)


def context():
    bot = SimpleNamespace(id=99, token='fixture-token', local_mode=True,
                          edit_message_text=AsyncMock(), send_video=AsyncMock(), create_forum_topic=AsyncMock())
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
            ('ready offer', 'Открыть', 'ui:chat:open:opaque', '123', None, True),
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
            user_card = vod_actions(ctx, 8, 8, markup, fragment_vod_id='123')
            self.assertTrue(any(b.text == DOWNLOAD_FRAGMENT for row in user_card.inline_keyboard for b in row))
            group_card = vod_actions(ctx, 7, -100, markup, fragment_vod_id='123', live=True)
            self.assertEqual(markup, group_card)
            live_card = vod_actions(ctx, 7, 7, markup, fragment_vod_id='123', live=True)
            self.assertTrue(any(b.text == DOWNLOAD_FRAGMENT for row in live_card.inline_keyboard for b in row))
            ctx.user_data['download_ui'] = {'owner':7, 'chat':7, 'vod_id':'123', 'operation':'opaque'}
            for phase in ('waiting', 'running', 'cancelling'):
                with self.subTest(phase=phase):
                    ctx.user_data['download_ui']['phase'] = phase
                    rows = cancel_keyboard(ctx).inline_keyboard
                    self.assertEqual([[CANCEL]], [[button.text for button in row] for row in rows])
                    self.assertTrue(rows[0][0].callback_data.startswith('ui:pending_cancel'))
                    self.assertEqual(ui.PAUSE_VIDEO, ui.Progress(ctx.bot, 7, 'job', '', (0, 30))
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
            if name == 'expired':
                raise web.HTTPForbidden()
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
            with self.assertRaises(hls.CDNAccessError):
                await hls._fetch(session, f'http://127.0.0.1:{port}/expired', 20)
        self.assertEqual({'retry':2, 'missing':1, 'large':1, 'expired':1},seen)



class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_vodvod_worker_rejects_disabled_nonowner_and_mixed_id_before_checkpoint(self):
        isolated_privileges(self)
        identity=fixture_identity()
        source=vodvod.source(identity,hashlib.sha256(fixture_manifest(identity)).hexdigest())
        for enabled,owner,vod in [('false',7,None),('true',8,None),('true',7,'123')]:
            with self.subTest(enabled=enabled,owner=owner,vod=vod), patch.dict(os.environ,{'TCD_VODVOD_ENABLED':enabled}):
                with self.assertRaises(hls.VideoError):
                    self.manager.start(owner,owner,(0,12),vodvod.quality(),self.progress,
                                       vod=vod,duration=12,source=source)
                self.assertIsNone(self.manager.state.read())
        self.manager.index.assert_not_awaited()

    async def test_vodvod_premium_admission_survives_revoke_until_pause_but_cannot_resume(self):
        isolated_privileges(self)
        db_privileges.grant(8)
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        source = vodvod.source(identity, hashlib.sha256(manifest).hexdigest())
        del self.manager.index

        async def fetch(session, url, size, **kwargs):
            if url == vodvod.API + '/channels/@' + identity.login:
                return json.dumps([fixture_row(identity)])
            if url == vodvod.API + fixture_row(identity)['Link']:
                return manifest
            return 7

        async def build(session, index, cursor, *args, **kwargs):
            self.assertEqual(7, await index.fetch(session, index[cursor].url, 100, target=Mock()))
            return await self.make_part(session, index, cursor, *args, **kwargs)

        async def send(**kwargs):
            message = await self.send(**kwargs)
            message.chat_id = 8
            self.manager.pause_after_part()
            return message

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        with (patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}),
              patch.object(hls, '_fetch', AsyncMock(side_effect=fetch)) as transport):
            task = self.manager.start(8, 8, (0, 11), vodvod.quality(), self.progress,
                                      vod=None, duration=12, source=source)
            db_privileges.revoke(8)  # After admission, before the first network fetch.
            self.assertIn('приостановлено', await task)
            saved = self.manager.current(8, 8)
            self.assertEqual((1, source), (saved['cursor'], saved['source']))
            self.assertIsNone(self.manager.own_checkpoint(9, 9))
            self.manager = self.new_manager()
            before = transport.await_count
            for retry in (False, True):
                with self.assertRaisesRegex(hls.VideoError, vodvod.UNAVAILABLE):
                    self.manager.resume(8, 8, saved['id'], self.progress, None, None, retry=retry)
            self.assertEqual(before, transport.await_count)
            self.assertEqual(video.VIDEO_CANCELLED, self.manager.abandon(8, 8, saved['id']))
            self.assertIsNone(self.manager.own_checkpoint(8, 8))

    async def test_vodvod_revoke_preserves_pending_delivery_reconciliation(self):
        isolated_privileges(self)
        db_privileges.grant(8)
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        source = vodvod.source(identity, hashlib.sha256(manifest).hexdigest())
        self.manager.index.return_value = vodvod.parse_selection(
            manifest, identity, source['playlist_sha256'], 0, 4, 8)
        self.ctx.bot.send_video.side_effect = TimedOut()
        with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}):
            task = self.manager.start(8, 8, (0, 4), vodvod.quality(), self.progress,
                                      vod=None, duration=12, source=source)
            self.assertEqual(video.UNKNOWN, await task)
            op = self.manager.current(8, 8)
            db_privileges.revoke(8)
            with self.assertRaisesRegex(hls.VideoError, vodvod.UNAVAILABLE):
                self.manager.resume(8, 8, op['id'], self.progress, None, None, retry=True)
            text, keyboard, _ = ui.saved_surface(self.manager, 8, op)
            self.assertIn(vodvod.UNAVAILABLE, text)
            self.assertEqual(1, len(keyboard.inline_keyboard))
            received = SimpleNamespace(
                from_user=SimpleNamespace(id=99), chat_id=8, message_id=42,
                video=SimpleNamespace(file_name=video.filename(op, 1), file_size=7, file_id='manual-id'))
            self.assertIn('Видео подтверждено.', self.manager.confirm(8, 8, received))
            self.assertEqual(1, self.manager.current(8, 8)['cursor'])
            self.assertEqual(video.VIDEO_CANCELLED, self.manager.abandon(8, 8, op['id']))
            self.ctx.bot.send_video.assert_awaited_once()

    async def test_vodvod_pause_restart_preserve_source_and_delivered_prefix(self):
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        source = vodvod.source(identity, hashlib.sha256(manifest).hexdigest())
        record = vodvod.Record(identity, 'fixture', False, fixture_row(identity)['Link'])
        del self.manager.index
        sent = []

        async def send(**kwargs):
            message = await self.send(**kwargs)
            sent.append(message.message_id)
            if message.message_id == 1:
                self.manager.pause_after_part()
            return message

        self.ctx.bot.send_video.side_effect = send
        with (patch.dict(os.environ, {'TCD_VODVOD_ENABLED':'true'}),
              patch.object(hls,'qualities',AsyncMock()) as twitch,
              patch.object(vodvod,'resolve',AsyncMock(return_value=record)) as resolve,
              patch.object(vodvod,'fetch_playlist',AsyncMock(return_value=manifest)) as fetch):
            task=self.manager.start(7,7,(0,11),vodvod.quality(),self.progress,vod=None,duration=12,source=source)
            self.assertIn('приостановлено',await task)
            saved=self.manager.current(7,7)
            self.assertEqual((source, None, 1),(saved['source'],saved['vod'],saved['cursor']))
            self.manager=self.new_manager()
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED':'false'}):
                with self.assertRaises(hls.VideoError):
                    self.manager.resume(7,7,saved['id'],self.progress,None,None)
            fetch.return_value=fixture_manifest(identity,prefix='b'*20)
            task=self.manager.resume(7,7,saved['id'],self.progress,None,None)
            self.assertIn('изменились',await task)
            self.assertEqual([1],sent)
            self.assertEqual(1,self.manager.current(7,7)['cursor'])
            fetch.return_value=manifest
            task=self.manager.resume(7,7,saved['id'],self.progress,None,None)
            self.assertIn('Частей: 3',await task)
            self.assertEqual([1,2,3],sent)
            self.assertTrue(all(call.args[2]==identity for call in resolve.await_args_list))
            twitch.assert_not_awaited()

    async def test_vodvod_refusal_does_not_refresh_or_restart_prefetch(self):
        identity=fixture_identity()
        manifest=fixture_manifest(identity)
        source=vodvod.source(identity,hashlib.sha256(manifest).hexdigest())
        self.manager.index.return_value=vodvod.parse_selection(manifest,identity,source['playlist_sha256'],0,12,7)
        cursors=[]
        async def build(session,index,cursor,*args,**kwargs):
            cursors.append(cursor)
            if cursor:
                raise hls.SourceAccessError('VodVod отказал')
            return await self.make_part(session,index,cursor,*args,**kwargs)
        self.build.side_effect=build
        with patch.dict(os.environ,{'TCD_VODVOD_ENABLED':'true'}):
            task=self.manager.start(7,7,(0,11),vodvod.quality(),self.progress,vod=None,duration=12,source=source)
            self.assertIn('Сервис отказал',await task)
        self.assertEqual([0,1],cursors)
        self.manager.index.assert_awaited_once()
        self.assertEqual(1,self.manager.current(7,7)['cursor'])
        self.ctx.bot.send_video.assert_awaited_once()

    async def test_vodvod_cancel_leaves_source_checkpoint_without_delivery(self):
        identity=fixture_identity()
        manifest=fixture_manifest(identity)
        source=vodvod.source(identity,hashlib.sha256(manifest).hexdigest())
        entered=asyncio.Event()
        async def wait_for_index(*args):
            entered.set()
            await asyncio.Event().wait()
        self.manager.index.side_effect=wait_for_index
        with patch.dict(os.environ,{'TCD_VODVOD_ENABLED':'true'}):
            task=self.manager.start(7,7,(0,11),vodvod.quality(),self.progress,vod=None,duration=12,source=source)
            await asyncio.wait_for(entered.wait(),2)
            self.assertTrue(self.manager.cancel(task))
            self.assertIn('Подготовка остановлена',await task)
        stored=self.manager.current(7,7)
        self.assertEqual((source,0,[]),(stored['source'],stored['cursor'],stored['confirmed']))
        self.ctx.bot.send_video.assert_not_awaited()

    async def test_live_pause_restart_and_cdn_refresh_keep_the_accepted_range(self):
        frozen = timeline.parse(BytesIO(live_manifest()), BASE, 0, 12, 12, live=True)
        del self.manager.index  # Exercise the real fetch / parse / anchor checks.
        manifest = live_manifest(4)
        visited = []
        sent = []

        async def fetch(_session, url, _maximum, *, target):
            self.assertEqual(BASE, url)
            target.write(manifest)

        async def build(session, index, cursor, *args, **kwargs):
            self.assertEqual(3, len(index))
            visited.append((cursor, index[cursor].url))
            if cursor == 1 and '?fresh' not in index[cursor].url:
                raise hls.CDNAccessError()
            return await self.make_part(session, index, cursor, *args, **kwargs)

        async def send(**kwargs):
            message = await self.send(**kwargs)
            sent.append(message.message_id)
            if message.message_id == 1:
                self.manager.pause_after_part()
            return message

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        with (patch.object(hls, 'qualities', AsyncMock(return_value=(16, [self.quality], True))) as qualities,
              patch.object(hls, '_fetch', AsyncMock(side_effect=fetch))):
            task = self.manager.start(7, 7, (0, 12), self.quality, self.progress,
                                      vod='123', duration=12, live_index=frozen)
            initial = self.manager.state.read()
            self.assertEqual((True, frozen.anchor, 3), (initial['live'], initial['anchor'], initial['total']))
            self.assertIn('приостановлено', await task)
            saved = self.manager.current(7, 7)
            self.assertEqual((1, [1]), (saved['cursor'], sent))
            self.manager = self.new_manager()
            qualities.return_value = (20, [self.quality], False)
            manifest = live_manifest(5, final=True)
            qualities.side_effect = [(20, [self.quality], False), (24, [self.quality], False)]

            async def refresh(*args, **kwargs):
                nonlocal manifest
                if len(visited) >= 2:
                    manifest = live_manifest(6, final=True, suffix='?fresh=1')
                return await fetch(*args, **kwargs)

            with patch.object(hls, '_fetch', AsyncMock(side_effect=refresh)):
                self.assertIn('Частей: 3', await self.manager.resume(7, 7, saved['id'], self.progress, None, None))
        self.assertEqual([0, 1, 1, 2], [cursor for cursor, _ in visited])
        self.assertEqual([1, 2, 3], sent)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = context()
        self.quality = hls.Quality('720p', 8, BASE)
        self.manager = self.new_manager()
        self.enterContext(patch('src.config.get_admin_user_id', return_value=7))
        self.enterContext(patch.object(video, 'RESERVE', 0))
        self.enterContext(patch.object(video, 'WORK', 0))
        self.index = timeline.parse(BytesIO(MEDIA), BASE, 0, 12, 12)
        self.build = self.enterContext(patch.object(parts, 'build', side_effect=self.make_part))
        self.manager.index = AsyncMock(return_value=self.index)
        self.ctx.bot.send_video.side_effect = self.send
        self.progress = AsyncMock()
        self.invocation = self.enterContext(patch.object(video, 'local_api_invocation', return_value='a'*32))

    def new_manager(self):
        manager = video.VideoJobs(self.ctx.application, self.root)
        self.ctx.application.bot_data[video.KEY] = manager
        return manager

    async def make_part(self, session, index, cursor, root, output, ratio, lease, guard, progress, *, stop=None, phase=None, gate=None):
        output.write_bytes(b'fixture')
        return parts.Part(cursor+1, Decimal(cursor*4), Decimal((cursor+1)*4),
                          640, 360, 7, 1, 'a'*64, duration=4.125)

    async def send(self, **kwargs):
        stream = kwargs['video'].input_file_content
        self.assertIsInstance(kwargs['video'], InputFile)
        self.assertEqual(b'fixture', stream.read())
        checkpoint = self.manager.state.read()
        self.assertEqual(checkpoint['sending']['next'] < checkpoint['total'], self.manager.intermediate)
        self.assertTrue(checkpoint['sending'])
        return SimpleNamespace(video=SimpleNamespace(file_size=7, file_id='fixture-id'),
                               chat_id=7, message_id=checkpoint['sending']['number'])

    def start(self, start=0, end=12, caption=None):
        # Exercise the ordinary sendVideo path with a partial selection.
        return self.manager.start(7, 7, (start, end), self.quality, self.progress,
                                  vod='123', duration=13, caption=caption)

    def recover(self, op, retry=False):
        self.manager = self.new_manager()
        self.manager.index = AsyncMock(return_value=self.index)
        return self.manager.resume(7, 7, op['id'], self.progress, None, None, retry=retry)

    def rich_bot(self, *, pause=False, fail_at=None):
        from src.telegram_api import LOCAL_BASE_URL
        bot = self.ctx.bot
        bot.base_url = LOCAL_BASE_URL + bot.token
        calls = []

        async def post(method, api_kwargs, **timeouts):
            saved = self.manager.state.read()
            self.assertTrue(saved['sending']['rich_attempted'])
            self.assertEqual(7, api_kwargs['chat_id'])
            self.assertEqual(b'fixture', api_kwargs['clip'].input_file_content.read())
            blocks = api_kwargs['rich_message']['blocks']
            media = blocks[1]['blocks'] if blocks[1]['type'] == 'slideshow' else blocks[1:]
            calls.append((method, api_kwargs.get('message_id'), blocks[0]['text'],
                          [b['video']['media'] for b in media]))
            if fail_at == len(calls):
                raise TimedOut()
            if pause and len(calls) == 1:
                self.manager.pause_after_part()
            videos = [dict(type='video', video=dict(file_id=f'part{i+1}', file_size=7))
                      for i in range(len(media))]
            result = dict(type='slideshow', blocks=videos) if len(videos) > 1 else videos[0]
            return dict(message_id=77, chat=dict(id=7, type='private'),
                        rich_message=dict(blocks=[blocks[0], result]))

        bot.do_api_request = post
        return calls

    def full(self, duration=12):
        return self.manager.start(7, 7, (0, duration), self.quality, self.progress,
                                  vod='123', duration=duration, card='🎬 VOD\n🗓 дата')

    async def test_rich_full_pause_restart_private_owner(self):
        calls = self.rich_bot(pause=True)
        self.assertIn('приостановлено', await self.full())
        saved = self.manager.current(7, 7)
        self.assertEqual(77, saved['confirmed'][0]['message_id'])
        with self.assertRaises(hls.VideoError):
            self.manager.resume(8, 8, saved['id'], self.progress, None, None)
        self.assertIn('Частей: 3', await self.recover(saved))
        self.assertEqual([('sendRichMessage', None), ('editMessageText', 77), ('editMessageText', 77)],
                         [c[:2] for c in calls])
        self.assertEqual(['part1', 'part2', 'attach://clip'], calls[-1][3])
        self.assertIn('🗓 дата\n📺 720p', calls[-1][2])
        self.assertEqual([0, 1, 2], [c.args[2] for c in self.build.call_args_list])
        self.assertFalse(list(self.root.glob('range-work-*')))
        self.ctx.bot.send_video.assert_not_called()
        self.ctx.bot.create_forum_topic.assert_not_called()

    async def test_rich_short_single(self):
        self.manager.index.return_value = timeline.parse(BytesIO(b'#EXTM3U\n#EXTINF:4.0,\n0.ts\n#EXT-X-ENDLIST\n'),
                                                         BASE, 0, 4, 4)
        calls = self.rich_bot()
        self.assertEqual(video.SENT, await self.full(4))
        self.assertEqual(1, len(calls))
        self.assertEqual('sendRichMessage', calls[0][0])
        self.assertIn('Готово', calls[0][2])

    async def test_rich_uncertain_edit_has_no_resend_or_manual_video_confirmation(self):
        calls = self.rich_bot(fail_at=2)
        self.assertIn('подтвердить', await self.full())
        saved = self.manager.current(7, 7)
        self.assertEqual(1, saved['cursor'])
        self.assertIn('Повтор заблокирован', ui.recovery_text(saved))
        self.assertNotIn('resend', str(ui.operation_actions(saved)))
        with self.assertRaisesRegex(hls.VideoError, 'карточку'):
            self.manager.confirm(7, 7, SimpleNamespace())
        with self.assertRaisesRegex(hls.VideoError, 'заблокирован'):
            self.recover(saved, retry=True)
        self.assertEqual(saved, self.manager.current(7, 7))
        self.assertEqual(2, len(calls))
        self.ctx.bot.send_video.assert_not_called()

    async def test_legacy_topic_resume_continues_in_dm_after_confirmed_part(self):
        async def pause(**kwargs):
            self.manager.pause_after_part()
            return await self.send(**kwargs)

        self.ctx.bot.send_video.side_effect = pause
        await self.start()
        saved = self.manager.current(7, 7)
        self.assertNotIn('topic_id', saved)
        self.assertEqual(1, saved['cursor'])
        saved['topic_id'] = 321
        saved['duration'] = 12  # Full legacy job, no delivery marker.
        self.manager.state.save(saved, path=self.root / self.manager.state.user_name(7))
        self.ctx.bot.send_video.side_effect = self.send
        self.assertIn('Частей: 3', await self.recover(saved))
        self.assertEqual([0, 1, 2], [c.args[2] for c in self.build.call_args_list])
        self.ctx.bot.create_forum_topic.assert_not_called()
        self.assertEqual([7, 7, 7], [c.kwargs['chat_id'] for c in self.ctx.bot.send_video.await_args_list])
        for call in self.ctx.bot.send_video.await_args_list:
            self.assertNotIn('message_thread_id', call.kwargs)

    async def test_single_file_has_neutral_progress_caption_and_completion(self):
        self.manager.index.return_value = timeline.parse(BytesIO(MEDIA), BASE, 0, 4, 12)
        progress = ui.Progress(self.ctx.bot, 7, 'job', 'VOD', (0, 4))
        self.assertEqual(video.SENT, await self.start(end=4, caption=progress.caption))
        self.ctx.bot.create_forum_topic.assert_not_called()
        self.assertNotIn('message_thread_id', self.ctx.bot.send_video.await_args.kwargs)
        self.assertEqual([None], [call.args[2] for call in self.progress.await_args_list if call.args[0] == 'send'])
        self.assertTrue(all(call.args[2] is None for call in self.progress.await_args_list))
        self.assertNotIn('Часть', self.ctx.bot.send_video.await_args.kwargs['caption'])
        self.assertTrue(self.ctx.bot.send_video.await_args.kwargs['video'].filename.endswith('-1.mp4'))
        self.assertIn('00-00-00_00-00-04', self.ctx.bot.send_video.await_args.kwargs['video'].filename)

    async def test_single_unknown_delivery_can_be_confirmed_without_part_language(self):
        self.manager.index.return_value = timeline.parse(BytesIO(MEDIA), BASE, 0, 4, 12)
        self.ctx.bot.send_video.side_effect = TimedOut()
        self.assertEqual(video.UNKNOWN, await self.start(end=4))
        op = self.manager.state.read()
        self.assertIsNone(video.pending_part_number(op))
        received = SimpleNamespace(
            from_user=SimpleNamespace(id=99), chat_id=7, message_id=42,
            video=SimpleNamespace(file_name=video.filename(op, 1), file_size=7, file_id='manual-id'))
        self.assertEqual('Видео подтверждено. Откройте /video, чтобы завершить задачу.',
                         self.manager.confirm(7, 7, received))
        self.assertEqual(video.SENT, await self.recover(op))
        self.ctx.bot.send_video.assert_awaited_once()

    async def test_commits_delivery_before_releasing_spool_and_building_next(self):
        progress = ui.Progress(self.ctx.bot, 7, 'job', 'VOD', (0, 12))
        result = await self.start(caption=progress.caption)
        phases = [call.args for call in self.progress.await_args_list]
        self.assertEqual(('prepare', 0, None), phases[0])
        self.assertTrue(all(number is None for _, _, number in phases[:phases.index(('send', None, 1))]))
        self.assertEqual([1, 2, 3], [number for phase, _, number in phases if phase == 'send'])
        self.assertEqual(['Часть 1', 'Часть 2', 'Часть 3'], [
            call.kwargs['caption'].splitlines()[-1] for call in self.ctx.bot.send_video.await_args_list
        ])
        self.assertIn('Частей: 3', result)
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])
        self.assertEqual(3, self.ctx.bot.send_video.await_count)
        self.assertIsNone(self.manager.state.read())
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_part_timing_counts_actual_mp4_and_disk_wait_once(self):
        self.manager.index.return_value = timeline.parse(BytesIO(MEDIA), BASE, 0, 4, 12)
        now = 0.0

        async def sleep(seconds):
            nonlocal now
            now += seconds

        with (patch.object(video_timing, 'monotonic', side_effect=lambda: now),
              patch.object(video.asyncio, 'sleep', side_effect=sleep),
              patch.object(video.Budget, 'released', side_effect=[True, False, True]),
              self.assertLogs(video_timing.log, 'INFO') as logs):
            self.assertEqual(video.SENT, await self.start(end=4))

        self.assertEqual(1, len(logs.records))
        fields = dict(field.split('=', 1) for field in logs.records[0].getMessage().split()[1:])
        self.assertEqual({
            'part': '1',
            'outcome': 'done',
            'total_ms': '3000',
            'send_http_ms': '0',
            'disk_settle_ms': '3000',
            'hls_manifest_index_ms': '0',
            'mp4_bytes': '7',
            'mp4_duration_ms': '4125',
        }, fields)

    def enable_overlap(self):
        self.enterContext(patch.object(video.Budget, 'can_overlap', return_value=True))

    def acknowledge(self, **kwargs):
        marker = self.manager.state.read()['sending']
        self.assertEqual(b'fixture', kwargs['video'].input_file_content.read())
        return SimpleNamespace(video=SimpleNamespace(file_size=7, file_id='fixture-id'),
                               chat_id=7, message_id=marker['number'])

    async def test_pipeline_prepares_exact_successor_without_advancing_checkpoint(self):
        self.enable_overlap()
        prepared = asyncio.Event()
        real_build = self.make_part

        async def build(*args, **kwargs):
            if args[2] == 1:
                self.assertEqual(0, self.manager.state.read()['cursor'])
                self.assertEqual(1, self.manager.state.read()['sending']['number'])
                prepared.set()
            return await real_build(*args, **kwargs)

        async def send(**kwargs):
            marker = self.manager.state.read()['sending']
            if marker['number'] == 1:
                await asyncio.wait_for(prepared.wait(), 2)
                self.assertEqual(1, self.ctx.bot.send_video.await_count)
                self.assertEqual(0, self.manager.state.read()['cursor'])
            return self.acknowledge(**kwargs)

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        self.assertIn('Частей: 3', await self.start())
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])
        self.assertIsNone(self.manager.prefetch)
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_partial_pipeline_parks_then_reuses_verified_input_after_confirmation(self):
        self.enterContext(patch.object(video.Budget, 'can_overlap', return_value=False))
        self.enterContext(patch.object(video.Budget, 'partial_window', side_effect=[24, 0]))
        gates = asyncio.Queue()
        planned = []
        real_build = self.make_part

        async def build(*args, **kwargs):
            gate = kwargs.get('gate')
            if gate is not None:
                await gate.before(24)
                (args[3]/'segment-1').write_bytes(b'checked')
                planned.append(args[2])
                gates.put_nowait(gate)
                await gate.before(25)
                self.assertEqual(1, self.manager.current(7, 7)['cursor'])
                self.assertIsNone(self.manager.state.read()['sending'])
                self.assertEqual(b'checked', (args[3]/'segment-1').read_bytes())
                await gate.before(None)
            return await real_build(*args, **kwargs)

        async def send(**kwargs):
            if self.manager.state.read()['cursor'] == 0:
                gate = await asyncio.wait_for(gates.get(), 2)
                await asyncio.wait_for(gate.parked.wait(), 2)
                self.assertFalse(gate.released.is_set())
                self.assertEqual(0, self.manager.state.read()['cursor'])
            return self.acknowledge(**kwargs)

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        task = self.start()
        self.assertIn('Частей: 3', await asyncio.wait_for(asyncio.shield(task), 5))
        self.assertEqual([1], planned)
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_pipeline_resource_failure_retries_sequentially_after_confirmation(self):
        self.enable_overlap()

        async def send(**kwargs):
            if self.manager.state.read()['cursor'] == 0:
                await asyncio.gather(self.manager.prefetch, return_exceptions=True)
                self.assertEqual(0, self.manager.state.read()['cursor'])
            return self.acknowledge(**kwargs)

        self.ctx.bot.send_video.side_effect = send
        with patch.object(video.Budget, 'overlap_guard', side_effect=hls.VideoError('limit')):
            self.assertIn('Частей: 3', await self.start())
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_pipeline_uncertain_cancels_and_drains_successor_without_sending_it(self):
        self.enable_overlap()
        preparing = asyncio.Event()
        cleaned = asyncio.Event()
        real_build = self.make_part

        async def build(*args, **kwargs):
            if args[2] == 1:
                try:
                    preparing.set()
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    cleaned.set()
            return await real_build(*args, **kwargs)

        async def send(**_):
            await asyncio.wait_for(preparing.wait(), 2)
            raise TimedOut()

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        self.assertIn('подтвердить', await self.start())
        self.assertTrue(cleaned.is_set())
        self.assertEqual(0, self.manager.state.read()['cursor'])
        self.assertEqual(1, self.manager.state.read()['sending']['number'])
        self.ctx.bot.send_video.assert_awaited_once()
        self.assertIsNone(self.manager.prefetch)
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_shutdown_drains_pipeline_and_keeps_uncertain_upload_checkpoint(self):
        self.enable_overlap()
        preparing = asyncio.Event()
        drained = asyncio.Event()
        real_build = self.make_part

        async def build(*args, **kwargs):
            if args[2] == 1:
                try:
                    preparing.set()
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    drained.set()
            return await real_build(*args, **kwargs)

        async def send(**_):
            await asyncio.Future()

        self.build.side_effect = build
        self.ctx.bot.send_video.side_effect = send
        task = self.start()
        await asyncio.wait_for(preparing.wait(), 2)
        await self.manager.close()
        self.assertEqual(video.UNKNOWN, await task)
        self.assertTrue(drained.is_set())
        op = self.manager.state.read()
        self.assertEqual(0, op['cursor'])
        self.assertEqual(1, op['sending']['number'])
        self.assertIsNone(self.manager.prefetch)
        self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_pipeline_pause_cuts_only_lookahead_then_resumes_at_confirmed_boundary(self):
        for trigger in ('maintenance', 'cancel'):
            with self.subTest(trigger=trigger):
                self.enable_overlap()
                ready = asyncio.Event()
                real_build = self.make_part

                async def build(*args, **kwargs):
                    if args[2] == 1 and not ready.is_set():
                        ready.set()
                        await asyncio.Future()
                    return await real_build(*args, **kwargs)

                async def send(**kwargs):
                    if self.manager.state.read()['cursor'] == 0:
                        await asyncio.wait_for(ready.wait(), 2)
                        if trigger == 'maintenance':
                            self.manager.pause_after_part()
                        else:
                            self.assertTrue(self.manager.cancel(asyncio.current_task()))
                    return self.acknowledge(**kwargs)

                self.build.side_effect = build
                self.ctx.bot.send_video.side_effect = send
                self.assertIn('приостановлено', await self.start())
                op = self.manager.current(7, 7)
                self.assertEqual(1, op['cursor'])
                self.assertIsNone(op['sending'])
                self.assertIsNone(self.manager.prefetch)
                self.assertFalse(list(self.root.glob('range-work-*')))
                self.assertIn('Частей: 3', await self.recover(op))
                self.assertFalse(list(self.root.glob('range-work-*')))

    async def test_two_users_share_active_slot_but_parked_operations_coexist(self):
        ready = asyncio.Event()
        resume = asyncio.Event()
        real_build = self.make_part

        async def block(*args, **kwargs):
            ready.set()
            await resume.wait()
            return await real_build(*args, **kwargs)

        def start(user):
            return self.manager.start(user, user, (0, 12), self.quality, self.progress,
                                      vod='123', duration=13)

        async def attempt(user):
            try:
                return start(user)
            except hls.VideoError as exc:
                return str(exc)

        self.build.side_effect = block
        first, second = await asyncio.gather(attempt(7), attempt(8))
        self.assertIsInstance(first, asyncio.Task)
        self.assertEqual(video.BUSY, second)
        await asyncio.wait_for(ready.wait(), 2)
        self.assertEqual(video.OWN_ACTIVE, self.manager.status(7))
        self.assertEqual(video.BUSY, self.manager.status(8))
        self.assertTrue(self.manager.cancel(first))
        await first
        saved = self.manager.current(7, 7)
        self.assertIsNone(self.manager.state.read())
        self.assertEqual(video.OWN_SAVED, self.manager.status(7))
        self.assertIsNone(self.manager.status(8))

        ready.clear()
        second = start(8)
        await asyncio.wait_for(ready.wait(), 2)
        with self.assertRaises(hls.VideoError):
            self.manager.current(8, 8, saved['id'])
        self.assertTrue(self.manager.cancel(second))
        await second
        self.manager = self.new_manager()
        self.assertEqual(saved['id'], self.manager.current(7, 7)['id'])
        self.assertNotEqual(saved['id'], self.manager.current(8, 8)['id'])
        self.assertIsNone(self.manager.status(9))
        self.assertEqual('⚠️ Скачивание видео отменено',
                         self.manager.abandon(8, 8, self.manager.current(8, 8)['id']))
        self.assertEqual(video.OWN_SAVED, self.manager.status(7))

    async def test_entitlement_rechecked_on_resume_and_pinned_during_run(self):
        role = {8: 'delegate'}
        self.enterContext(patch.object(video.admin_access, 'role', side_effect=role.get))
        manifest = b'#EXTM3U\n' + b''.join(b'#EXTINF:10,\n%d.ts\n' % i for i in range(31)) + b'#EXT-X-ENDLIST\n'
        self.manager.index.return_value = timeline.parse(BytesIO(manifest), BASE, 0, 310, 310)
        entered = asyncio.Event()

        async def block(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        self.build.side_effect = block
        task = self.manager.start(8, 8, (0, 310), self.quality, self.progress, vod='123', duration=310)
        role.clear()
        await asyncio.wait_for(entered.wait(), 2)
        self.manager.cancel(task)
        await task
        parked = self.manager.current(8, 8)
        with self.assertRaisesRegex(hls.VideoError, 'Premium'):
            self.manager.resume(8, 8, parked['id'], self.progress, None, None)
        self.assertEqual(parked, self.manager.current(8, 8))
        role[8] = 'delegate'
        entered.clear()
        task = self.manager.resume(8, 8, parked['id'], self.progress, None, None)
        await asyncio.wait_for(entered.wait(), 2)
        self.manager.cancel(task)
        await task

    async def test_free_five_minutes_and_bounded_hls_expansion(self):
        for duration, interval, permitted in (
            (20, (0,20), True), (300, (0,300), True), (301, (1,301), True),
            (301, (0,301), False),
        ):
            with self.subTest(duration=duration, interval=interval):
                if permitted:
                    video.VideoJobs.validate_range(interval, duration, video.FREE_SECONDS)
                else:
                    with self.assertRaisesRegex(hls.VideoError, 'Premium'):
                        video.VideoJobs.validate_range(interval, duration, video.FREE_SECONDS)
        # The nominal interval fits, but its first source segment exceeds the
        # permitted technical rounding. Never fetch a media payload in that case.
        self.manager.index.return_value = timeline.parse(
            BytesIO(b'#EXTM3U\n#EXTINF:60,\n0.ts\n#EXT-X-ENDLIST\n'), BASE, 11, 59, 60)
        result = await self.manager.start(8, 8, (11, 59), self.quality, self.progress,
                                          vod='123', duration=60)
        self.assertIn('Границы сегментов', result)
        self.build.assert_not_awaited()

    async def test_foreign_uncertain_global_fence_and_owner_only_resolution(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        await self.manager.start(8, 8, (0, 12), self.quality, self.progress, vod='123', duration=13)
        op = self.manager.current(8, 8)
        self.assertEqual(video.FENCED, self.manager.status(9))
        with self.assertRaises(hls.VideoError):
            await self.manager.release(8, 8, op['id'], admin=True)
        self.manager.abandon(8, 8, op['id'])
        self.assertEqual(video.FENCED, self.manager.status(9))
        with self.assertRaisesRegex(hls.VideoError, 'экземпляра'):
            await self.manager.release(7, 7, op['id'], admin=True)
        self.invocation.return_value = 'b'*32
        await self.manager.release(7, 7, op['id'], admin=True)
        self.assertIsNone(self.manager.status(9))

    async def test_admin_releases_fence_without_deleting_open_task_or_delivery_prefix(self):
        async def send(**kwargs):
            op = self.manager.state.read()
            if op['sending']['number'] == 2:
                raise TimedOut()
            result = await self.send(**kwargs)
            result.chat_id = kwargs['chat_id']
            return result

        self.ctx.bot.send_video.side_effect = send
        self.ctx.bot.send_message = AsyncMock()
        await self.manager.start(8, 8, (0, 12), self.quality, self.progress, vod='123', duration=13)
        original = self.manager.current(8, 8)
        await self.manager.notify_blocked()
        await self.manager.notify_blocked()
        self.ctx.bot.send_message.assert_awaited_once()
        self.assertEqual(video.FENCED, self.manager.status(9))
        self.invocation.return_value = 'b'*32
        await self.manager.release(7, 7, original['id'], admin=True)
        self.manager = self.new_manager()
        self.assertEqual(video.OWN_SAVED, self.manager.status(8))
        self.assertIsNone(self.manager.status(9))
        parked = self.manager.current(8, 8)
        self.assertEqual(original['confirmed'], parked['confirmed'])
        self.assertEqual(original['cursor'], parked['cursor'])
        self.assertTrue(parked['sending']['released'])

        received = SimpleNamespace(
            from_user=SimpleNamespace(id=99), chat_id=8, message_id=42,
            video=SimpleNamespace(file_name=video.filename(parked, 2), file_size=7, file_id='manual-id'))
        self.manager.state.save(dict(original, owner=9, chat=9, id='9'*32))
        with self.assertRaisesRegex(hls.VideoError, video.FENCED):
            self.manager.confirm(8, 8, received)
        self.assertEqual(9, self.manager.state.read()['owner'])
        self.manager.state.save(None)
        self.manager.confirm(8, 8, received)
        self.assertEqual(2, self.manager.current(8, 8)['cursor'])

    async def test_parked_resume_refreshes_disk_budget_after_other_data_growth(self):
        initial = 30 * video.GIB
        disk = SimpleNamespace(free=initial)

        async def stop_after_first(**kwargs):
            self.manager.pause_after_part()
            return await self.send(**kwargs)

        self.ctx.bot.send_video.side_effect = stop_after_first
        with (patch.object(video.shutil, 'disk_usage', return_value=disk),
              patch.object(video, 'RESERVE', 12 * video.GIB), patch.object(video, 'WORK', 7 * video.GIB)):
            self.assertIn('приостановлено', await self.start())
            parked = self.manager.current(7, 7)
            self.assertEqual(1, parked['cursor'])
            self.assertEqual([initial], parked['disk_budget']['free'])
            self.assertIsNone(self.manager.state.read())
            disk.free -= 2 * video.GIB
            self.manager = self.new_manager()
            self.manager.index = AsyncMock(return_value=self.index)

            parked_path = self.root / self.manager.state.user_name(7)
            real_replace = os.replace
            for destination in (parked_path, self.manager.state.path):
                def replace_checkpoint(source, target):
                    if target == destination:
                        raise OSError('simulated checkpoint write failure')
                    return real_replace(source, target)

                with patch.object(os, 'replace', side_effect=replace_checkpoint):
                    with self.assertRaises(OSError):
                        self.manager.resume(7, 7, parked['id'], self.progress, None, None)
                self.assertFalse(self.manager.active)
                self.assertIsNone(self.manager.state.read())
                self.assertEqual(1, self.manager.current(7, 7)['cursor'])
                self.assertEqual(parked['confirmed'], self.manager.current(7, 7)['confirmed'])
                self.assertFalse(list(self.root.glob('.video-checkpoint-*')))
                self.build.assert_awaited_once()

            self.ctx.bot.send_video.side_effect = self.send
            task = self.manager.resume(7, 7, parked['id'], self.progress, None, None)
            active = self.manager.state.read()
            self.assertEqual([disk.free], active['disk_budget']['free'])
            self.assertEqual(parked['confirmed'], active['confirmed'])
            self.assertIn('Частей: 3', await task)
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])

    async def test_uncertain_budget_refresh_requires_fence_resolution_and_keeps_pending_part(self):
        initial = 30 * video.GIB
        disk = SimpleNamespace(free=initial)
        self.ctx.bot.send_video.side_effect = TimedOut()
        with patch.object(video.shutil, 'disk_usage', return_value=disk):
            self.assertIn('подтвердить', await self.start())
            pending = self.manager.state.read()
            self.invocation.return_value = 'b'*32
            disk.free -= video.GIB
            self.assertIn('Свободное место снизилось', await self.recover(pending, retry=True))
            with self.assertRaisesRegex(hls.VideoError, 'Свободное место снизилось'):
                await self.manager.release(7, 7, pending['id'], admin=True)
            self.assertEqual(pending['disk_budget'], self.manager.state.read()['disk_budget'])
            self.assertEqual(pending['sending'], self.manager.state.read()['sending'])
            self.assertEqual(video.FENCED, self.manager.status(8))
            self.ctx.bot.send_video.assert_awaited_once()

            disk.free = initial
            await self.manager.release(7, 7, pending['id'], admin=True)
            parked = self.manager.current(7, 7)
            self.assertEqual(dict(pending['sending'], released=True), parked['sending'])
            self.assertIsNone(self.manager.state.read())
            disk.free -= 2 * video.GIB
            self.ctx.bot.send_video.side_effect = self.send
            task = self.recover(parked, retry=True)
            active = self.manager.state.read()
            self.assertEqual([disk.free], active['disk_budget']['free'])
            self.assertEqual(parked['sending'], active['sending'])
            self.assertIn('Частей: 3', await task)
        self.assertEqual([0, 0, 1, 2], [call.args[2] for call in self.build.call_args_list])

    async def test_fence_notice_retries_without_lock_and_persists_only_success(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        await self.start()
        sends = 0

        async def notify(*args):
            nonlocal sends
            sends += 1
            with self.manager.spool(clean=False):
                self.assertFalse(self.manager.state.read()['fence_notified'])
            if sends == 1:
                raise TimedOut()
            return SimpleNamespace(message_id=42)

        self.ctx.bot.send_message = AsyncMock(side_effect=notify)
        with patch.object(video, '_FENCE_RETRY_DELAY', 0):
            await asyncio.gather(self.manager.notify_blocked(), self.manager.notify_blocked())
        self.assertTrue(self.manager.state.read()['fence_notified'])
        self.manager = self.new_manager()
        await self.manager.notify_blocked()
        self.assertEqual(2, self.ctx.bot.send_message.await_count)

    async def test_notice_does_not_mark_a_new_send_and_persistent_error_is_bounded(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        await self.start()
        pending = self.manager.state.read()
        newer = dict(pending, sending=dict(pending['sending'], nonce='b'*12))

        async def replace_fence_during_notice(*args):
            with self.manager.spool(clean=False):
                self.manager.state.save(newer)
            return SimpleNamespace(message_id=42)

        self.ctx.bot.send_message = AsyncMock(side_effect=replace_fence_during_notice)
        await self.manager.notify_blocked()
        self.assertEqual(newer, self.manager.state.read())
        self.ctx.bot.send_message = AsyncMock(side_effect=TimedOut())
        with patch.object(video, '_FENCE_RETRY_DELAY', 0):
            for _ in range(3):
                await self.manager.notify_blocked()
        self.assertEqual(2, self.ctx.bot.send_message.await_count)
        self.assertFalse(self.manager.state.read()['fence_notified'])

    async def test_checkpoint_keeps_control_and_cover_when_parked_and_reopened(self):
        async def stop(**kwargs):
            self.manager.pause_after_part()
            return await self.send(**kwargs)
        self.ctx.bot.send_video.side_effect=stop
        cover='https://static-cdn.jtvnw.net/cf_vods/sample/thumb/thumb0-720x405.jpg'
        task=self.manager.start(7,7,(0,12),self.quality,self.progress,vod='123',duration=13,cover=cover)
        key=self.manager.operation['id']
        self.manager.bind_control(7,key,20,True)
        await task
        self.manager=self.new_manager()
        stored=self.manager.current(7,7,key)
        self.assertEqual(cover,stored['cover'])
        self.assertEqual({'message':20,'photo':True},stored['control'])
        self.assertEqual(1,stored['cursor'])
        self.manager.bind_control(7,key,21,True)
        self.assertEqual(21,self.manager.current(7,7,key)['control']['message'])

    async def test_legacy_checkpoint_parks_and_failed_write_does_not_launch_video(self):
        async def fail(*args, **kwargs):
            raise hls.VideoError('fixture unavailable')

        self.build.side_effect = fail
        await self.start()
        old = self.manager.current(7, 7)
        (self.root / self.manager.state.user_name(7)).replace(self.manager.state.path)
        self.manager = self.new_manager()
        with self.manager.spool(clean=False):
            self.manager.park_idle()
        self.assertEqual(old, self.manager.current(7, 7))
        self.assertEqual(old['cursor'], self.manager.current(7, 7)['cursor'])
        self.build.reset_mock()
        with patch.object(self.manager.state, 'save', side_effect=OSError):
            with self.assertRaises(OSError):
                self.manager.start(8, 8, (0, 12), self.quality, self.progress, vod='123', duration=13)
        self.assertFalse(self.manager.active)
        self.build.assert_not_awaited()
        self.assertEqual(old, self.manager.current(7, 7))
        self.manager.state.path.write_text('{', encoding='utf-8')
        with self.assertRaises(OSError):
            self.manager.status(8)
        self.assertEqual('{', self.manager.state.path.read_text(encoding='utf-8'))

    async def test_uncertain_delivery_survives_restart_and_never_replays_automatically(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        result = await self.start()
        self.assertIn('подтвердить', result)
        op = self.manager.state.read()
        self.assertEqual(0, op['cursor'])
        self.assertEqual('a'*64, op['sending']['sha256'])
        self.ctx.bot.send_video.assert_awaited_once()
        self.assertFalse(list(self.root.glob('range-work-*')))
        with self.assertRaisesRegex(hls.VideoError, 'уточните'):
            self.recover(op)
        received = SimpleNamespace(
            from_user=SimpleNamespace(id=99), chat_id=7, message_id=42,
            video=SimpleNamespace(file_name=video.filename(op, 1), file_size=7, file_id='manual-id'))
        with self.assertRaises(hls.VideoError):
            self.manager.confirm(8, 8, received)
        self.manager.confirm(7, 7, received)
        self.assertEqual(1, self.manager.current(7, 7)['cursor'])
        self.ctx.bot.send_video.side_effect = self.send
        self.assertIn('Частей: 3', await self.recover(op))
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])

    async def test_sequential_send_can_pause_between_files_but_not_during_final_file(self):
        requested = []
        async def send(**kwargs):
            requested.append(self.manager.cancel(asyncio.current_task()))
            return await self.send(**kwargs)

        self.ctx.bot.send_video.side_effect = send
        with (patch.object(video.Budget, 'can_overlap', return_value=False),
              patch.object(video.Budget, 'partial_window', return_value=0)):
            self.assertIn('приостановлено', await self.start())
            op = self.manager.current(7, 7)
            self.assertEqual(1, op['cursor'])
            self.assertEqual([True], requested)
            self.assertIn('приостановлено', await self.recover(op))
            self.assertIn('Частей: 3', await self.recover(op))
        self.assertEqual([True, True, False], requested)
        self.assertEqual([0, 1, 2], [call.args[2] for call in self.build.call_args_list])

    async def test_maintenance_requests_pause_then_releases_slot_before_next_part(self):
        coordinator = Coordinator(self.ctx.application, AsyncMock(), AsyncMock())
        async def send(**kwargs):
            response = await coordinator.command('prepare', 'token', object())
            self.assertEqual('busy', response['status'])
            return await self.send(**kwargs)
        self.ctx.bot.send_video.side_effect = send
        self.assertIn('приостановлено', await self.start())
        op = self.manager.current(7, 7)
        self.assertEqual(1, op['cursor'])
        self.build.assert_awaited_once()
        with self.manager.spool():
            self.assertFalse(self.manager.active)
        response = await coordinator.command('prepare', 'next', object())
        self.assertEqual('ready', response['status'])

    async def test_cancel_preparation_and_resource_pause_remain_resumable(self):
        entered = asyncio.Event()
        async def block(*args, **kwargs):
            entered.set()
            await asyncio.sleep(60)
        self.build.side_effect = block
        task = self.start()
        await asyncio.wait_for(entered.wait(), 4)
        self.assertTrue(self.manager.cancel(task))
        self.assertIn(video.PREPARATION_STOPPED, await task)
        self.assertFalse(list(self.root.glob('range-work-*')))
        self.ctx.bot.send_video.assert_not_awaited()
        self.build.side_effect = self.make_part
        op = self.manager.current(7, 7)
        with patch.object(video.Budget, 'settle', AsyncMock(side_effect=TimeoutError)):
            self.assertIn('Доставлено', await self.recover(op))
        self.assertEqual(1, self.manager.current(7, 7)['cursor'])
        self.ctx.bot.send_video.assert_awaited_once()
        result = self.manager.abandon(7, 7, op['id'])
        self.assertIn('Видеослот защищён', result)
        self.assertTrue(self.manager.state.read()['closed'])
        await self.manager.release(7, 7, op['id'])
        self.assertIsNone(self.manager.state.read())

    async def test_verification_timeout_resumes_after_confirmed_part(self):
        async def build(session, index, cursor, root, output, *args, **kwargs):
            if cursor == 1:
                output.write_bytes(b'unverified')
                await parts._verify(output, (1, 1), 4, None, Mock())
            return await self.make_part(session, index, cursor, root, output, *args, **kwargs)

        async def blocked_probe(*args, **kwargs):
            await asyncio.Event().wait()

        self.build.side_effect = build
        with (patch.object(video.Budget, 'can_overlap', return_value=False),
              patch.object(video.Budget, 'partial_window', return_value=0),
              patch.object(parts, 'VERIFY_TIMEOUT', 0),
              patch.object(parts, '_probe', side_effect=blocked_probe),
              self.assertLogs(parts.__name__, 'WARNING') as logs):
            result = await self.start()
            self.assertIn('Истекло время подготовки', result)
            self.assertIn('phase=mp4_probe', logs.output[-1])
        saved = self.manager.current(7, 7)
        self.assertEqual(1, saved['cursor'])
        self.assertEqual(1, len(saved['confirmed']))
        self.assertEqual('4', saved['confirmed'][0]['end'])
        self.assertIsNone(saved['sending'])
        self.assertIsNone(saved['settle_free'])
        self.assertFalse(list(self.root.glob('range-work-*')))
        self.ctx.bot.send_video.assert_awaited_once()

        self.build.side_effect = self.make_part
        with (patch.object(video.Budget, 'can_overlap', return_value=False),
              patch.object(video.Budget, 'partial_window', return_value=0)):
            self.assertIn('Частей: 3', await self.recover(saved))
        self.assertEqual([0, 1, 1, 2], [call.args[2] for call in self.build.call_args_list])
        self.assertEqual(3, self.ctx.bot.send_video.await_count)
        self.assertIsNone(self.manager.own_checkpoint(7, 7))

    async def test_cancel_after_confirmed_part_has_no_delivery_summary(self):
        async def send_then_pause(*args, **kwargs):
            self.assertTrue(self.manager.cancel(asyncio.current_task()))
            return await self.send(*args, **kwargs)

        self.ctx.bot.send_video.side_effect = send_then_pause
        await self.start()
        op = self.manager.current(7, 7)
        self.assertEqual(1, len(op['confirmed']))
        self.assertEqual('⚠️ Скачивание видео отменено', self.manager.abandon(7, 7, op['id']))
        self.assertIsNone(self.manager.state.saved(7))
        self.ctx.bot.send_video.assert_awaited_once()

    async def test_changed_manifest_pauses_without_reopening_confirmed_prefix(self):
        with patch.object(video.Budget, 'settle', AsyncMock(side_effect=TimeoutError)):
            await self.start()
        op = self.manager.current(7, 7)
        self.manager = self.new_manager()
        shifted = timeline.parse(BytesIO(MEDIA.replace(b'2.ts', b'other.ts')), BASE, 0, 12, 12)
        self.manager.index = AsyncMock(return_value=shifted)
        result = await self.manager.resume(7, 7, op['id'], self.progress, None, None)
        self.assertIn('Плейлист Twitch изменился', result)
        self.ctx.bot.send_video.assert_awaited_once()

    async def test_disk_drift_accumulates_against_durable_operation_baseline(self):
        source = (b'#EXTM3U\n' + b''.join(f'#EXTINF:4,\n{number}.ts\n'.encode() for number in range(4))
                  + b'#EXT-X-ENDLIST\n')
        self.index = timeline.parse(BytesIO(source), BASE, 0, 16, 16)
        self.manager.index.return_value = self.index
        initial = 30 * video.GIB
        disk = SimpleNamespace(free=initial)

        async def send(**kwargs):
            response = await self.send(**kwargs)
            disk.free -= 100 * video.MIB
            return response

        self.ctx.bot.send_video.side_effect = send
        with (patch.object(video.shutil, 'disk_usage', return_value=disk),
              patch.object(video, '_SETTLE_TIMEOUT', .03), patch.object(video, '_SETTLE_INTERVAL', .005)):
            task = self.manager.start(7, 7, (0,16), self.quality, self.progress, vod='123', duration=17)
            self.assertIn('Свободное место снизилось', await task)
            op = self.manager.state.read()
            self.assertEqual([initial], op['disk_budget']['free'])
            self.assertEqual(3, op['cursor'])
            self.assertEqual(['4', '8', '12'], [part['end'] for part in op['confirmed']])
            self.assertIn('Свободное место снизилось', await self.recover(op))
            self.assertEqual([0,1,2], [call.args[2] for call in self.build.call_args_list])
            self.assertEqual(3, self.ctx.bot.send_video.await_count)
            disk.free = initial
            self.assertIn('Частей: 4', await self.recover(op))
        self.assertIsNone(self.manager.state.read())

    async def test_cdn_refresh_revalidates_once_and_rebuilds_only_current_part(self):
        renewed = timeline.parse(BytesIO(MEDIA.replace(b'.ts', b'.ts?refreshed=1')), BASE, 0, 12, 12)
        self.manager.index.side_effect = [self.index, renewed]
        visited = []

        async def build(session, index, cursor, root, output, *args, **kwargs):
            visited.append((cursor, index is renewed))
            if cursor == 1 and index is self.index:
                (root/'partial').touch()
                raise hls.CDNAccessError()
            self.assertFalse((root/'partial').exists())
            if cursor >= 1:
                self.assertEqual(1, self.manager.state.read()['confirmed'][0]['message_id'])
            return await self.make_part(session, index, cursor, root, output, *args, **kwargs)

        self.build.side_effect = build
        self.assertIn('Частей: 3', await self.start())
        self.assertEqual([(0,False), (1,False), (1,True), (2,True)], visited)
        self.assertEqual(2, self.manager.index.await_count)
        self.assertEqual(3, self.ctx.bot.send_video.await_count)

    async def test_second_cdn_refusal_stops_without_another_refresh_or_delivery(self):
        self.manager.index.side_effect = [self.index, self.index]
        async def build(session, index, cursor, *args, **kwargs):
            if cursor:
                raise hls.CDNAccessError()
            return await self.make_part(session, index, cursor, *args, **kwargs)
        self.build.side_effect = build
        self.assertIn('Twitch больше не отдаёт', await self.start())
        self.assertEqual(2, self.manager.index.await_count)
        self.assertEqual([0, 1, 1], [call.args[2] for call in self.build.call_args_list])
        self.ctx.bot.send_video.assert_awaited_once()
        self.assertEqual(1, self.manager.current(7, 7)['cursor'])

    async def test_cdn_refresh_rejects_changed_index_before_downloading_again(self):
        changed = timeline.parse(BytesIO(MEDIA.replace(b'2.ts', b'changed.ts')), BASE, 0, 12, 12)
        self.manager.index.side_effect = [self.index, changed]
        async def build(session, index, cursor, *args, **kwargs):
            if cursor:
                raise hls.CDNAccessError()
            return await self.make_part(session, index, cursor, *args, **kwargs)
        self.build.side_effect = build
        self.assertIn('Плейлист Twitch изменился', await self.start())
        self.assertEqual([0,1], [call.args[2] for call in self.build.call_args_list])
        self.ctx.bot.send_video.assert_awaited_once()
        op = self.manager.current(7, 7)
        self.assertEqual(self.index.anchor, op['anchor'])
        self.assertEqual('4', op['confirmed'][0]['end'])

    async def test_refresh_rejects_changed_quality_or_duration_before_fetching_media(self):
        changed_quality = replace(self.quality, bandwidth=self.quality.bandwidth + 1)
        async def expired(session, index, cursor, *args, **kwargs):
            if cursor:
                raise hls.CDNAccessError()
            return await self.make_part(session, index, cursor, *args, **kwargs)
        self.build.side_effect = expired
        for iteration, (duration, quality) in enumerate([(14, self.quality), (13, changed_quality)]):
            if iteration:
                self.manager.abandon(7, 7, self.manager.current(7, 7)['id'])
            self.build.reset_mock()
            self.ctx.bot.send_video.reset_mock()
            self.manager.state.save(None)
            self.manager.index.reset_mock()
            async def index(session, op, path):
                if self.manager.index.await_count == 1:
                    return self.index
                return await video.VideoJobs.index(self.manager, session, op, path)
            self.manager.index.side_effect = index
            with (patch.object(hls, 'qualities', AsyncMock(return_value=(duration, [quality]))) as qualities,
                  patch.object(hls, '_fetch', AsyncMock()) as fetch):
                self.assertIn('Выбранная дорожка или длительность VOD изменилась', await self.start())
            qualities.assert_awaited_once()
            fetch.assert_not_awaited()
            self.ctx.bot.send_video.assert_awaited_once()
            self.assertEqual(1, self.manager.current(7, 7)['cursor'])

    async def test_unknown_retry_requires_new_invocation_and_disk_then_rebuilds_exact_part(self):
        initial = 30 * video.GIB
        disk = SimpleNamespace(free=initial)

        async def send(**kwargs):
            if self.manager.state.read()['cursor'] == 1:
                raise TimedOut()
            return await self.send(**kwargs)

        self.ctx.bot.send_video.side_effect = send
        with patch.object(video.shutil, 'disk_usage', return_value=disk):
            self.assertIn('подтвердить', await self.start())
            op = self.manager.state.read()
            self.assertEqual('a'*32, op['sending']['fence_invocation'])
            self.assertEqual('4', op['confirmed'][0]['end'])
            self.assertIn('Не подтверждено завершение', await self.recover(op, retry=True))
            self.assertEqual(op, self.manager.state.read())
            self.invocation.return_value = 'b'*32
            disk.free -= 300 * video.MIB
            self.assertIn('Свободное место снизилось', await self.recover(op, retry=True))
            self.assertEqual(op, self.manager.state.read())
            self.assertEqual(2, self.ctx.bot.send_video.await_count)
            disk.free = initial
            self.ctx.bot.send_video.side_effect = self.send
            self.progress.reset_mock()
            self.assertIn('Частей: 3', await self.recover(op, retry=True))
            recovery_phases = [call.args for call in self.progress.await_args_list]
            self.assertEqual(('prepare', 0, 2), recovery_phases[0])
            self.assertEqual([2, 3], [number for phase, _, number in recovery_phases if phase == 'send'])
        self.assertEqual([0,1,1,2], [call.args[2] for call in self.build.call_args_list])
        self.assertEqual(2, self.build.call_args_list[-2].kwargs['stop'])
        self.assertEqual(4, self.ctx.bot.send_video.await_count)

    async def test_close_unknown_keeps_durable_fence_and_pins_process_after_crash(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        self.invocation.return_value = None
        self.assertIn('подтвердить', await self.start())
        op = self.manager.state.read()
        self.assertNotIn('fence_invocation', op['sending'])
        self.assertIn('Видеослот защищён', self.manager.abandon(7, 7, op['id']))
        self.manager = self.new_manager()
        state = self.manager.state.read()
        self.assertTrue(state['closed'])
        self.assertEqual(op['sending'], state['sending'])
        self.assertEqual(op['disk_budget'], state['disk_budget'])
        with self.assertRaisesRegex(hls.VideoError, 'сохранённое скачивание видео'):
            self.start()
        with self.assertRaisesRegex(hls.VideoError, 'Не подтверждено'):
            await self.manager.release(7, 7, op['id'])
        self.invocation.return_value = 'b'*32
        with self.assertRaisesRegex(hls.VideoError, 'Не подтверждено'):
            await self.manager.release(7, 7, op['id'])
        self.manager = self.new_manager()
        self.assertEqual('b'*32, self.manager.state.read()['sending']['fence_invocation'])
        with self.assertRaisesRegex(hls.VideoError, 'Не подтверждено'):
            await self.manager.release(7, 7, op['id'])
        self.invocation.return_value = 'c'*32
        self.assertIn('Видеослот освобождён', await self.manager.release(7, 7, op['id']))
        self.assertIsNone(self.manager.state.read())
        self.ctx.bot.send_video.assert_awaited_once()

    async def test_retry_rejects_different_bytes_without_replacing_checkpoint(self):
        self.ctx.bot.send_video.side_effect = TimedOut()
        await self.start()
        op = self.manager.state.read()
        self.invocation.return_value = 'b'*32
        async def altered(*args, **kwargs):
            part = await self.make_part(*args, **kwargs)
            return replace(part, digest='b'*64)
        self.build.side_effect = altered
        self.assertIn('без изменений', await self.recover(op, retry=True))
        self.assertEqual(op, self.manager.state.read())
        self.ctx.bot.send_video.assert_awaited_once()


class SourceOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def test_unused_download_is_cancelled_and_removed_on_probe_error(self):
        index = timeline.parse(BytesIO(MEDIA), BASE, 0, 12, 12)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def download(_, path, url, limit):
            path.write_bytes(b'fixture')
            if not url.endswith('old.ts'):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return path.stat().st_size

        async def probe(*_):
            await asyncio.wait_for(started.wait(), 1)
            raise hls.VideoError('fixture probe rejected')

        with (tempfile.TemporaryDirectory() as folder,
              patch.object(parts, '_download', download), patch.object(parts, '_probe', probe)):
            root = Path(folder)
            with self.assertRaisesRegex(hls.VideoError, 'fixture probe rejected'):
                await parts.build(None, index, 0, root, root/'part.mp4', None, None, Mock(), AsyncMock())
            self.assertTrue(cancelled.is_set())
            self.assertFalse((root/'segment-1').exists())
            self.assertFalse((root/'segment-2').exists())


class ProbeLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def probe(self, kind, metadata):
        # The stream lines appear after all packet lines in compact ffprobe output.
        lines = [
            'packet|stream_index=0|dts=0|duration=1920|flags=K_',
            'packet|stream_index=1|dts=0|duration=3000|flags=K_',
            'packet|stream_index=2|dts=0|flags=K_',
            'stream|index=0|codec_name=aac|codec_type=audio|time_base=1/90000',
            'stream|index=1|codec_name=h264|codec_type=video|time_base=1/90000',
            'stream|index=2|codec_name=' + metadata + '|codec_type=data|time_base=1/90000',
        ]
        stdout = asyncio.StreamReader()
        stdout.feed_data(('\n'.join(lines) + '\n').encode())
        stdout.feed_eof()
        process = SimpleNamespace(stdout=stdout, stderr=None, stdin=Mock(), returncode=0, wait=AsyncMock(return_value=0))
        with (patch.object(parts, '_spawn', AsyncMock(return_value=process)),
              patch.object(parts, '_feed', AsyncMock())):
            return await parts._probe(['-f', kind, '-i', 'pipe:0'], [Path('fixture')], None, Mock())

    async def test_timed_id3_is_not_counted_as_media_in_mpegts(self):
        media = await self.probe('mpegts', 'timed_id3')
        self.assertEqual((1, 1), media.counts)
        self.assertTrue(media.key)
        with patch.object(parts, 'PACKETS', 2):
            with self.assertRaisesRegex(hls.VideoError, 'предел числа медиапакетов'):
                await self.probe('mpegts', 'timed_id3')

    async def test_other_streams_remain_rejected(self):
        for kind, metadata in (('mpegts', 'bin_data'), ('mov', 'timed_id3')):
            with self.subTest(kind=kind, metadata=metadata), self.assertLogs(parts.__name__, 'WARNING') as logs:
                with self.assertRaisesRegex(hls.VideoError, 'проверку полноты'):
                    await self.probe(kind, metadata)
            self.assertIn('reason=stream_layout', logs.output[0])


class VerificationDeadlineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(root) / 'part.mp4'
        self.output.write_bytes(b'fixture')
        self.media = parts.Media((2, 2), ('High', '640', '360'), True, (), duration=4)
        self.probe = self.enterContext(patch.object(parts, '_probe', AsyncMock(return_value=self.media)))
        self.proof = self.enterContext(patch.object(parts, '_check_media', AsyncMock()))
        self.proc = SimpleNamespace(wait=AsyncMock(return_value=0))
        self.spawn = self.enterContext(patch.object(parts, '_spawn', AsyncMock(return_value=self.proc)))
        self.cleanup = self.enterContext(patch.object(parts, '_finish_media', AsyncMock()))
        self.guard = Mock()

    async def verify(self):
        return await parts._verify(self.output, (2, 2), 4, None, self.guard,
                                   paths=[self.output], padding={self.output: (0, set())})

    async def test_full_verification_uses_new_deadline_and_all_checks(self):
        self.assertEqual(600, parts.VERIFY_TIMEOUT)
        with patch.object(parts.asyncio, 'timeout', wraps=asyncio.timeout) as deadline:
            self.assertEqual((640, 360, hashlib.sha256(b'fixture').hexdigest(), 4),
                             await self.verify())
        deadline.assert_called_once_with(600)
        self.probe.assert_awaited_once()
        self.proof.assert_awaited_once()
        self.assertEqual(2, self.spawn.await_count)
        self.assertEqual(2, self.cleanup.await_count)

    async def test_deadline_logs_exact_interrupted_stage(self):
        real_timeout = asyncio.timeout
        for phase in ('mp4_probe', 'packet_fingerprint', 'decode_start', 'decode_seek', 'file_sha256'):
            with self.subTest(phase=phase):
                self.probe.side_effect = self.proof.side_effect = self.spawn.side_effect = None
                deadline = real_timeout(600)

                async def expire(*args, **kwargs):
                    deadline.reschedule(asyncio.get_running_loop().time())
                    await asyncio.Event().wait()

                async def decode(*args, **kwargs):
                    await expire()

                with (patch.object(parts.asyncio, 'timeout', return_value=deadline),
                      patch.object(parts.resource_slot, 'blocking', wraps=parts.resource_slot.blocking) as blocking,
                      self.assertLogs(parts.__name__, 'WARNING') as logs):
                    if phase == 'mp4_probe':
                        self.probe.side_effect = expire
                    elif phase == 'packet_fingerprint':
                        self.proof.side_effect = expire
                    elif phase in ('decode_start', 'decode_seek'):
                        blocked = SimpleNamespace(wait=decode)
                        self.spawn.side_effect = [blocked, self.proc] if phase == 'decode_start' else [self.proc, blocked]
                    else:
                        blocking.side_effect = expire
                    with self.assertRaises(TimeoutError):
                        await self.verify()
                self.assertTrue(deadline.expired())
                self.assertEqual([f'WARNING:{parts.__name__}:video_verify_timeout phase={phase} limit_seconds=600'],
                                 logs.output)

    async def test_external_cancellation_does_not_report_deadline(self):
        entered = asyncio.Event()

        async def block():
            entered.set()
            await asyncio.Event().wait()

        self.spawn.return_value = SimpleNamespace(wait=block)
        with self.assertNoLogs(parts.__name__, 'WARNING'):
            task = asyncio.create_task(self.verify())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.cleanup.assert_awaited_once()

    async def test_inner_slot_timeout_does_not_report_verification_deadline(self):
        self.probe.side_effect = parts.resource_slot.SlotUnavailable('wait_deadline')
        with self.assertNoLogs(parts.__name__, 'WARNING'):
            with self.assertRaises(parts.resource_slot.SlotUnavailable):
                await self.verify()


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
class MediaTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def ffmpeg(*args, cwd):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', *args], cwd=cwd, check=True,
                       capture_output=True, timeout=120)

    async def build_fixture(self, root, kind, width=160, *, live=False):
        source = root/'source.mp4'
        await asyncio.to_thread(self.ffmpeg, '-f', 'lavfi', '-i', f'testsrc2=size={width}x96:rate=30',
                                '-f', 'lavfi', '-i', 'sine=sample_rate=48000', '-t', '16',
                                '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2',
                                '-g', '60', '-sc_threshold', '0', '-c:a', 'aac', str(source), cwd=root)
        ext = 'ts' if kind == 'mpegts' else 'm4s'
        await asyncio.to_thread(self.ffmpeg, '-i', str(source), '-c', 'copy', '-f', 'hls',
                                '-hls_list_size', '0', '-hls_time', '2', '-hls_flags', 'independent_segments',
                                '-hls_segment_type', kind, '-hls_segment_filename', 'clip%02d.'+ext,
                                'source.m3u8', cwd=root)
        manifest = (root/'source.m3u8').read_bytes()
        if live:
            manifest = manifest.replace(b'#EXT-X-MEDIA-SEQUENCE:0\n', LIVE_HEADER.split(b'\n', 1)[1])
            manifest = manifest.replace(b'#EXT-X-ENDLIST\n', b'')
        return timeline.parse(BytesIO(manifest), BASE, 1, 15, 16, live=live)

    async def assets(self, root, index, cap):
        work = root/'work'
        work.mkdir()
        output = work/'out.mp4'
        sources = []
        reference = root/'reference.mp4'
        for pos in range(len(index)):
            filename = index[pos].url.split('/')[-1]
            sources.append(root/filename)
        init = root/'init.mp4' if index[0].initialization else None
        await parts._mux(([init] if init else []) + sources, init, reference, None, lambda *_: None)

        async def fetch(session, url, limit, *, target, provider='Twitch'):
            if index.fetch is not None:
                self.assertEqual('Сервис',provider)
            data = (root/url.split('/')[-1]).read_bytes()
            self.assertLessEqual(len(data), limit)
            target.write(data)
            return len(data)

        def packet_hashes(path):
            lines = subprocess.check_output(
                ['ffmpeg','-v','error','-i',str(path),'-map','0:v','-map','0:a','-c','copy','-f','framehash','-'],
                timeout=60).decode().splitlines()
            return [[row.rsplit(',',1)[1].strip() for row in lines if row.startswith(str(stream)+',')]
                    for stream in (0,1)]

        gathered = [[], []]
        ranges = []
        cursor, ratio = 0, None
        with patch.object(hls, '_fetch', side_effect=fetch), patch.object(hls, 'MAX_VIDEO_BYTES', cap):
            while cursor < len(index):
                part = await parts.build(None, index, cursor, work, output, ratio, None, lambda *_: None, AsyncMock())
                ranges.append((part.start, part.end))
                ratio, cursor = part.ratio, part.next_cursor
                self.assertLessEqual(part.size, cap)
                for dest, found in zip(gathered, await asyncio.to_thread(packet_hashes, output)):
                    dest.extend(found)
                for asset in work.iterdir():
                    asset.unlink()
        self.assertGreater(len(ranges), 1)
        self.assertEqual(0, ranges[0][0])
        self.assertEqual(16, ranges[-1][1])
        self.assertTrue(all(a[1] == b[0] for a,b in zip(ranges, ranges[1:])))
        self.assertEqual(await asyncio.to_thread(packet_hashes, reference), gathered)

    async def test_ts_and_fmp4_fit_and_preserve_packets_across_parts(self):
        for kind in ('mpegts','fmp4'):
            with tempfile.TemporaryDirectory() as folder, self.subTest(kind=kind):
                root = Path(folder)
                index = await self.build_fixture(root, kind)
                await self.assets(root, index, 225000)

    async def test_live_ts_and_fmp4_use_the_same_verified_multipart_mux(self):
        for kind in ('mpegts','fmp4'):
            with tempfile.TemporaryDirectory() as folder, self.subTest(kind=kind):
                root = Path(folder)
                index = await self.build_fixture(root, kind, live=True)
                await self.assets(root, index, 225000)

    async def test_vodvod_synthetic_ts_uses_same_verified_multipart_mux(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            fixture=await self.build_fixture(root,'mpegts')
            self.assertEqual(8,len(fixture))
            identity=fixture_identity(16_000)
            manifest=fixture_manifest(identity,(2,)*8)
            for pos in range(8):
                (root/f'clip{pos:02d}.ts').rename(root/f'{pos}{"-muted" if pos==1 else ""}.ts')
            index=vodvod.parse_selection(manifest,identity,hashlib.sha256(manifest).hexdigest(),0,16,7)
            with patch.dict(os.environ,{'TCD_VODVOD_ENABLED':'true'}),patch('src.config.get_admin_user_id',return_value=7):
                await self.assets(root,index,225000)

    @staticmethod
    def corrupt_padding(clean, count):
        packet_size = 188
        video_pid = 256  # FFmpeg's first elementary stream in the synthetic TS.
        last_video = next(clean[pos:pos+packet_size] for pos in range(len(clean)-packet_size, -1, -packet_size)
                          if ((clean[pos+1] & 31) << 8 | clean[pos+2]) == video_pid)
        return b''.join(bytes((0x47, 0x01, 0x00, 0x20 | ((last_video[3] + step) & 15), 183, 0)) + b'\xff'*182
                        for step in range(1, count+1))

    async def test_partial_source_pause_keeps_real_probe_output_and_skips_redownload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = await self.build_fixture(root, 'mpegts')
            work = root/'work'
            work.mkdir()
            output = work/'part.mp4'
            first = (root/'clip00.ts').read_bytes()
            gate = video.SegmentGate(hls.MAX_SEGMENT_BYTES + len(first) - 1)
            gate.report = AsyncMock()
            fetches = []

            async def fetch(_, url, limit, *, target):
                name = url.rsplit('/', 1)[-1]
                fetches.append(name)
                return target.write((root/name).read_bytes())

            with patch.object(hls, '_fetch', fetch), video_timing.profile_part(1) as timing:
                task = asyncio.create_task(parts.build(None, index, 0, work, output, None, None,
                                                        Mock(), AsyncMock(), stop=2, gate=gate))
                try:
                    await asyncio.wait_for(gate.parked.wait(), 5)
                    self.assertEqual(['clip00.ts'], fetches)
                    self.assertEqual(1, timing['ffprobe_starts'])
                    self.assertFalse(output.exists())
                    self.assertEqual(first, (work/'segment-0').read_bytes())
                    gate.released.set()
                    part = await asyncio.wait_for(asyncio.shield(task), 10)
                    self.assertEqual(2, part.next_cursor)
                    self.assertEqual(['clip00.ts', 'clip01.ts'], fetches)
                    self.assertEqual(3, timing['ffprobe_starts'])  # Two source probes and one MP4 probe.
                    self.assertEqual(len(first), timing['pipeline_ahead_bytes'])
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_partial_handoff_waits_for_inflight_lookahead_write(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = await self.build_fixture(root, 'mpegts')
            work = root/'work'
            work.mkdir()
            output = work/'part.mp4'
            gate = video.SegmentGate(2*hls.MAX_SEGMENT_BYTES)
            gate.report = AsyncMock()
            writing = asyncio.Event()
            finish = asyncio.Event()
            second = (root/'clip01.ts').read_bytes()

            async def fetch(_, url, limit, *, target):
                name = url.rsplit('/', 1)[-1]
                if name == 'clip01.ts':
                    target.write(second[:188])
                    writing.set()
                    await finish.wait()
                    target.write(second[188:])
                    return len(second)
                return target.write((root/name).read_bytes())

            with patch.object(hls, '_fetch', fetch):
                build = asyncio.create_task(parts.build(None, index, 0, work, output, None, None,
                                                         Mock(), AsyncMock(), stop=2, gate=gate))
                handoff = None
                try:
                    await asyncio.wait_for(writing.wait(), 5)
                    handoff = asyncio.create_task(gate.wait_for_stable_files(build))
                    await asyncio.sleep(0)
                    self.assertFalse(gate.parked.is_set())
                    self.assertFalse(handoff.done())
                    finish.set()
                    self.assertTrue(await asyncio.wait_for(handoff, 5))
                    self.assertEqual(second, (work/'segment-1').read_bytes())
                    self.assertFalse(output.exists())
                    gate.released.set()
                    self.assertEqual(2, (await asyncio.wait_for(build, 10)).next_cursor)
                finally:
                    tasks = [task for task in (build, handoff) if task is not None]
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def test_mpegts_stuffing_repair_preserves_both_media_streams(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = await self.build_fixture(root, 'mpegts')
            sources = [root/'clip00.ts', root/'clip01.ts']
            first, second = (path.read_bytes() for path in sources)
            stuffing = self.corrupt_padding(first, 2)
            sources[0].write_bytes(first + stuffing)
            shifted = bytearray(second)
            for pos in range(0, len(shifted), 188):
                if ((shifted[pos+1] & 31) << 8 | shifted[pos+2]) == 256:
                    shifted[pos+3] = (shifted[pos+3] & 0xf0) | ((shifted[pos+3] + 2) & 15)
            sources[1].write_bytes(shifted)
            output = root/'out.mp4'
            with self.assertLogs(parts.__name__, 'WARNING') as logs:
                with self.assertRaisesRegex(hls.VideoError, 'повреждённый пакет'):
                    await parts._mux(sources, None, output, None, Mock())
            self.assertIn('reason=corrupt_input_packet', logs.output[0])

            async def fetch(_, url, limit, *, target):
                data = (root/url.rsplit('/', 1)[-1]).read_bytes()
                self.assertLessEqual(len(data), limit)
                target.write(data)
                return len(data)

            work = root/'work'
            work.mkdir()
            with patch.object(hls, '_fetch', fetch), video_timing.profile_part(1) as timing:
                part = await parts.build(None, index, 0, work, output, None, None, Mock(), AsyncMock(), stop=2)
            self.assertEqual((0, 4, 2), (part.start, part.end, part.next_cursor))
            # Mux, one proof per input and output, and two decode checks.
            self.assertEqual(6, timing['ffmpeg_starts'])
            self.assertFalse((work/'proof.ffconcat').exists())
            sources[0].write_bytes(first)
            sources[1].write_bytes(second)
            reference = root/'reference.mp4'
            await parts._mux(sources, None, reference, None, Mock())
            self.assertEqual(reference.read_bytes(), output.read_bytes())

            # An almost identical tail with non-stuffing bytes is never repaired.
            sources[0].write_bytes(first + stuffing[:-1] + b'\x00')
            self.assertIsNone(parts._ts_padding(sources[0]))

    def test_ts_counter_columns_keep_payload_and_unaffected_pids(self):
        def packet(pid, header):
            return bytes((0x47, (pid >> 8) | 0x40, pid & 255, header)) + bytes(range(184))

        raw = packet(0x100, 0x10) + packet(0x200, 0x11) + packet(0x101, 0x3f)
        expected = packet(0x100, 0x1f) + packet(0x200, 0x11) + packet(0x101, 0x3d)
        self.assertEqual(expected, b''.join(parts._ts_chunks(BytesIO(raw), {0x100: 1, 0x101: 2}, None)))

    async def test_ts_repair_rejects_changed_media_even_when_packet_counts_match(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            a, b = root/'a', root/'b'
            a.mkdir()
            b.mkdir()
            await self.build_fixture(a, 'mpegts')
            await self.build_fixture(b, 'mpegts', width=224)
            incoming = a/'clip00.ts'
            incoming.write_bytes(incoming.read_bytes() + self.corrupt_padding(incoming.read_bytes(), 1))
            output = root/'different.mp4'
            await parts._mux([b/'clip00.ts'], None, output, None, Mock())
            padding = {incoming: parts._ts_padding(incoming)}
            self.assertIsNotNone(padding[incoming])
            expected = (await parts._probe(parts._format_args(None), [incoming], None, Mock())).counts
            with self.assertLogs(parts.__name__, 'WARNING') as logs:
                with self.assertRaisesRegex(hls.VideoError, 'проверку полноты'):
                    await parts._verify(output, expected, 2, None, Mock(), paths=[incoming], padding=padding)
            self.assertIn('reason=media_fingerprint_mismatch', logs.output[0])

    async def test_map_change_starts_new_mp4_and_gap_keeps_confirmed_prefix(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root/'first', root/'second'
            first.mkdir()
            second.mkdir()
            await self.build_fixture(first, 'fmp4')
            await self.build_fixture(second, 'fmp4', width=224)
            files = {'initA.mp4': first/'init.mp4', 'same.mp4': first/'init.mp4', 'initB.mp4': second/'init.mp4'}
            for key, path in (('a', first/'clip00.m4s'), ('b', first/'clip01.m4s'), ('c', second/'clip00.m4s')):
                files[key+'.m4s'] = path
            manifest = b"""#EXTM3U
#EXT-X-MAP:URI="initA.mp4"
#EXTINF:2,
a.m4s
#EXT-X-MAP:URI="same.mp4"
#EXTINF:2,
b.m4s
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="initB.mp4"
#EXTINF:2,
c.m4s
#EXT-X-GAP
#EXTINF:2,
gap.m4s
#EXT-X-ENDLIST
"""
            index = timeline.parse(BytesIO(manifest), BASE, 0, 8, 8)
            work = root/'work'
            work.mkdir()
            output = work/'output.mp4'
            async def fetch(session, url, limit, *, target):
                file = files[url.rsplit('/',1)[1]]
                data = file.read_bytes()
                target.write(data)
                return len(data)
            with patch.object(hls, '_fetch', side_effect=fetch):
                a = await parts.build(None, index, 0, work, output, None, None, lambda *_: None, AsyncMock())
                self.assertEqual((0,4,160), (a.start,a.end,a.width))
                for file in work.iterdir():
                    file.unlink()
                b = await parts.build(None, index, a.next_cursor, work, output, None, None,
                                      lambda *_: None, AsyncMock())
                self.assertEqual((4,6,224), (b.start,b.end,b.width))
                with self.assertRaisesRegex(hls.VideoError,'отсутствует сегмент'):
                    await parts.build(None, index, b.next_cursor, work, output, None, None,
                                      lambda *_: None, AsyncMock())

    async def test_200000_packet_guard_with_6_x_ffmpeg(self):
        # Same low-bitrate safety check on Linux CI (Ubuntu 24.04) and Windows.
        print(subprocess.check_output(['ffmpeg', '-version'], text=True).splitlines()[0], flush=True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            await asyncio.to_thread(self.ffmpeg, '-f', 'lavfi', '-i', 'testsrc2=size=80x48:rate=60',
                                    '-f', 'lavfi', '-i', 'sine=sample_rate=48000', '-t', '8',
                                    '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2',
                                    '-c:a', 'aac', 'seed.mp4', cwd=root)
            for duration in (1850, 1900):
                await asyncio.to_thread(self.ffmpeg, '-stream_loop','240','-i','seed.mp4','-t',str(duration),
                                        '-c','copy','output.mp4', cwd=root)
                task = parts._probe(['-i',str(root/'output.mp4')], (), None, lambda *_: None)
                if duration < 1900:
                    scanned = await task
                    self.assertGreater(sum(scanned.counts), 190000)
                    self.assertLessEqual(sum(scanned.counts), parts.PACKETS)
                else:
                    with self.assertRaisesRegex(hls.VideoError, 'медиапакетов'):
                        await task
