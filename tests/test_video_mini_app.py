import asyncio
import hashlib
import hmac
import json
import os
import time
import unittest
from pathlib import Path
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode
from aiohttp.test_utils import TestClient, TestServer

from src import video_fragments, video_mini_app as mini
from src.ui.ui_keyboards import vod_link_button
from src.twitch_api import storyboard, video_hls as hls, vodvod
from test_vodvod import fixture_identity, fixture_manifest, fixture_row
from test_delegated_admin import isolated_privileges
from src.database import db_privileges

TOKEN = '123456:fixture'
OWNER = 7


def signed(date, owner=OWNER):
    fields = {'auth_date': str(date), 'user': json.dumps({'id': owner}), 'query_id': 'test-query'}
    text = '\n'.join(f'{k}={fields[k]}' for k in sorted(fields))
    key = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
    return urlencode({**fields, 'hash': hmac.new(key, text.encode(), hashlib.sha256).hexdigest()})


class MiniAppTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = int(time.time())
        self.manager = NS(root=Path('unused'), start=Mock(return_value=object()), cancel=Mock(), sending=False, active=False, current=Mock(side_effect=hls.VideoError('no task')), service_status=Mock(return_value=None), slot_ready=Mock(return_value=True), status=Mock(return_value=None))
        self.app = NS(bot=NS(token=TOKEN, local_mode=True), running=True,
                      bot_data={video_fragments.KEY: self.manager},
                      create_task=Mock(side_effect=lambda coro: coro.close()))
        self.server = mini.MiniApp(self.app, 'https://example.org/vod-fragment/')
        self.server.started_at = self.now - 10
        self.app.bot_data[mini.KEY] = self.server
        self.payload = dict(initData=signed(self.now), launch=mini.launch_value(TOKEN, OWNER, '123'))
        self.quality = hls.Quality('720p', 4_000_000, 'https://test.cloudfront.net/private?token=secret')
        self.record = mini.Selection('session', self.now + 600, 1000, [self.quality], None)
        self.server.selection = AsyncMock(return_value=self.record)
        self.enterContext(patch('src.config.get_admin_user_id', return_value=OWNER))
        self.enterContext(patch.object(video_fragments, 'check_space'))

    async def handle(self, submit=False, **overrides):
        return await self.server.handle(self.payload | overrides, submit=submit)

    async def test_vodvod_launch_is_bound_to_owner_and_never_uses_twitch(self):
        isolated_privileges(self)
        identity = fixture_identity()
        row = fixture_row(identity)
        record = vodvod.catalog_records(json.dumps([row]), identity.login)[0]
        source = vodvod.source(identity, hashlib.sha256(fixture_manifest(identity)).hexdigest())
        selection = mini.Selection('source-session', self.now + 600, 12, [vodvod.quality()], None, source=source)
        self.server.hidden_selection = AsyncMock(return_value=selection)
        with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}):
            button = self.server.hidden_button(OWNER, record)
            launch = button.web_app.url.split('?vod=',1)[1]
            self.assertTrue(launch.startswith('vv-'))
            self.assertEqual(403, (await self.handle(initData=signed(self.now, 8), launch=launch)).status)
            response = await self.handle(launch=launch)
            self.assertEqual(200,response.status)
            data = json.loads(response.body)
            self.assertNotIn('source', data)
            self.assertFalse(data['canStoryboard'])
            self.assertNotIn(identity.stream_id, response.body.decode())
            sprites = await self.server.handle(self.payload | {'launch':launch, 'session':'source-session'}, submit=False, sprites=True)
            self.assertIsNone(json.loads(sprites.body)['storyboard'])
            valid = dict(launch=launch, session='source-session', start=0, end=12, quality=0)
            self.assertEqual(200, (await self.handle(True, **valid)).status)
            self.assertEqual(200, (await self.handle(True, **valid)).status)
            self.manager.start.assert_called_once()
            self.assertEqual(source,self.manager.start.call_args.kwargs['source'])
            self.assertIsNone(self.manager.start.call_args.kwargs['vod'])
            self.assertIsNone(self.manager.start.call_args.kwargs['reply_markup'])
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED':'false'}):
                self.assertEqual(403, (await self.handle(launch=launch)).status)
        self.server.selection.assert_not_awaited()
        self.server.hidden_selection.assert_awaited_once()

    async def test_vodvod_http_rechecks_premium_for_existing_tokens_and_all_routes(self):
        isolated_privileges(self)
        identity = fixture_identity()
        record = vodvod.catalog_records(json.dumps([fixture_row(identity)]), identity.login)[0]
        source = vodvod.source(identity, hashlib.sha256(fixture_manifest(identity)).hexdigest())
        self.server.hidden_selection = AsyncMock(return_value=mini.Selection(
            'source-session', self.now + 600, 12, [vodvod.quality()], None, source=source))
        db_privileges.grant(8)
        with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}):
            launch = self.server.hidden_button(8, record).web_app.url.split('?vod=', 1)[1]
            payload = dict(initData=signed(self.now, 8), launch=launch, session='source-session',
                           start=0, end=12, quality=0)
            async with TestClient(TestServer(self.server.http())) as client:
                for user in (7, 9):
                    async with client.post(mini.PATH + 'api/data',
                                           json=payload | {'initData': signed(self.now, user)}) as response:
                        self.assertEqual(403, response.status)
                async with client.post(mini.PATH + 'api/data', json=payload) as response:
                    self.assertEqual(200, response.status)
                    self.assertEqual(12, (await response.json())['maxDuration'])
                # A revoked grant or an expired entitlement absent from the
                # current Premium registry must invalidate a still-live launch.
                db_privileges.revoke(8)
                for endpoint in ('data', 'submit', 'storyboard', 'notify'):
                    async with client.post(mini.PATH + 'api/' + endpoint, json=payload) as response:
                        self.assertEqual(403, response.status)
                self.manager.start.assert_not_called()
                db_privileges.grant(8)
                async with client.post(mini.PATH + 'api/submit', json=payload) as response:
                    self.assertEqual(200, response.status)
                db_privileges.revoke(8)
                async with client.post(mini.PATH + 'api/submit', json=payload) as response:
                    self.assertEqual(403, response.status)
                self.manager.start.assert_called_once()
                db_privileges.grant(8)
                with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'false'}):
                    for endpoint in ('data', 'submit', 'storyboard', 'notify'):
                        async with client.post(mini.PATH + 'api/' + endpoint, json=payload) as response:
                            self.assertEqual(403, response.status)
        self.server.selection.assert_not_awaited()

    async def test_metadata_reuses_session_and_never_exposes_playback_url(self):
        for _ in range(2):
            response = await self.handle()
            self.assertEqual(200, response.status)
            self.assertEqual([dict(id=0, label='720p', bandwidth=4_000_000, fps=60)],
                             json.loads(response.body)['qualities'])
            self.assertNotIn(b'secret', response.body)
        self.server.selection.assert_awaited_once_with('123', self.now + mini.AUTH_TTL)

    async def test_http_routes_no_store_and_request_size_limit(self):
        async with TestClient(TestServer(self.server.http())) as client:
            async with client.get(mini.PATH) as response:
                self.assertEqual(200, response.status)
                self.assertEqual('text/html', response.content_type)
                self.assertEqual('utf-8', response.charset)
                html = await response.text()
                self.assertIn('app.js', html)
                self.assertIn('app.css', html)
                self.assertEqual('no-store', response.headers['Cache-Control'])
                self.assertEqual('no-referrer', response.headers['Referrer-Policy'])
                self.assertEqual('nosniff', response.headers['X-Content-Type-Options'])
                self.assertIn("default-src 'none'", response.headers['Content-Security-Policy'])
            for asset, media_type in (('app.css', 'text/css'), ('app.js', 'javascript')):
                async with client.get(mini.PATH + asset) as response:
                    self.assertEqual(200, response.status)
                    self.assertEqual(media_type, response.content_type if asset.endswith('.css')
                                     else response.content_type.split('/')[-1])
            async with client.post(mini.PATH + 'api/data', json=self.payload) as response:
                self.assertEqual(200, response.status)
                self.assertEqual('session', (await response.json())['session'])
            async with client.post(mini.PATH + 'api/data', json={'initData': 'x' * 13000}) as response:
                self.assertEqual(413, response.status)

    def test_video_result_preserves_existing_status_and_explanatory_punctuation(self):
        self.assertEqual('✅ Видео отправлено', mini.result_text(video_fragments.SENT))
        self.assertEqual('⏸ ' + video_fragments.PREPARATION_STOPPED,
                         mini.result_text(video_fragments.PREPARATION_STOPPED))
        self.assertEqual('⚠️ ' + video_fragments.UNKNOWN, mini.result_text(video_fragments.UNKNOWN))

    async def test_tampering_expiry_other_users_restarts_and_wrong_vod(self):
        for data in (
            dict(initData=self.payload['initData'] + '&user=x'),
            dict(initData=signed(self.now).replace('test-query', 'tampered')),
            dict(initData=signed(self.now - 601)),
            dict(initData=signed(self.now + 30)),
            dict(initData=signed(self.server.started_at)),
            dict(initData=signed(self.now, 8)),
            dict(launch=self.payload['launch'].replace('123.', '124.', 1)),
        ):
            with self.subTest(data=data.keys()):
                self.assertEqual(403, (await self.handle(**data)).status)
        self.server.selection.assert_not_awaited()

    async def test_submission_validates_and_starts_only_once_even_when_repeated(self):
        self.record.card = '<b>VOD</b>\n🗓 дата\n🔴 LIVE'
        await self.handle()
        valid = dict(session=self.record.id, start=200, end=225, quality=0)
        for edit, status in ((dict(session='other'), 409), (dict(start=True), 400),
                             (dict(start=-1), 400), (dict(end=1001), 400),
                             (dict(end=150), 400), (dict(quality=1), 400)):
            self.assertEqual(status, (await self.handle(True, **(valid | edit))).status)
        self.manager.start.assert_not_called()
        responses = await asyncio.gather(*(self.handle(True, **valid) for _ in range(3)))
        self.assertTrue(all(json.loads(r.body) == {'accepted': True} for r in responses))
        self.manager.start.assert_called_once()
        caption = self.manager.start.call_args.kwargs['caption']
        self.assertIn('🗓 дата\n📺 720p\n🔴 LIVE', caption(200, 225, 1))
        buttons = self.manager.start.call_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual(((vod_link_button('https://www.twitch.tv/videos/123'),),), buttons)
        self.assertEqual((OWNER, OWNER, (200, 225), self.quality), self.manager.start.call_args.args[:4])
        self.assertEqual(409, (await self.handle(True, **(valid | {'end': 230}))).status)

    def test_saved_quality_in_cards_and_parts(self):
        for label, expected in [('1080p · 60 fps · исходное', '1080p · 60 fps'),
                                ('480p · 30 fps', '480p · 30 fps'),
                                (vodvod.QUALITY_LABEL, 'Максимальное качество')]:
            op = dict(card='🗓 дата\n⚫️ Не опубликован', quality=[label, 0, 0])
            op['card'] = mini.operation_card(op)
            card = mini.operation_card(op)
            self.assertEqual(f'🗓 дата\n📺 {expected}\n⚫️ Не опубликован', card)
            progress = mini.Progress(Mock(), OWNER, 'id', card, (0, 12))
            for text in (progress.caption(0, 12, 1), progress.message_text('✅ Готово')):
                self.assertTrue(text.startswith(card + '\n\n'))

    async def test_live_reopening_updates_duration_and_submit_freezes_one_selection(self):
        self.record.live = True
        updated = mini.Selection('updated', self.now + 600, 1200, [self.quality], None, live=True)
        self.server.selection.side_effect = [self.record, updated]
        self.manager.validate_range = video_fragments.VideoJobs.validate_range
        first = json.loads((await self.handle(opening='a'*32)).body)
        self.assertEqual((True, 1000), (first['live'], first['duration']))
        self.assertEqual(first['session'], json.loads((await self.handle(opening='a'*32)).body)['session'])
        opened = json.loads((await self.handle(opening='b'*32)).body)
        self.assertEqual(('updated', 1200), (opened['session'], opened['duration']))
        params = dict(start=0, end=1200, quality=0)
        self.assertEqual(409, (await self.handle(True, session=first['session'], **params)).status)
        with patch.object(video_fragments, 'free_limit', return_value=300):
            self.assertEqual(409, (await self.handle(True, session='updated', **params)).status)
        self.manager.start.assert_not_called()
        frozen = object()
        with patch.object(self.server, 'live_manifest', AsyncMock(return_value=frozen)) as manifest:
            self.assertEqual(200, (await self.handle(True, session='updated', **params)).status)
            self.assertEqual(200, (await self.handle(True, session='updated', **params)).status)
            manifest.assert_awaited_once()
        self.manager.start.assert_called_once()
        self.assertIs(frozen, self.manager.start.call_args.kwargs['live_index'])

    async def test_live_selection_uses_the_common_verified_hls_duration(self):
        shorter = hls.Quality('480p', 1_000_000, 'https://test.cloudfront.net/shorter')
        shifted = hls.Quality('360p', 500_000, 'https://test.cloudfront.net/shifted')
        async def manifest(_session, quality, *_args):
            if quality is shifted:
                raise hls.VideoError('shifted playlist')
            return 606 if quality is shorter else 609

        with (patch.object(hls, 'qualities', AsyncMock(return_value=(620, [self.quality, shorter, shifted], True))),
              patch.object(self.server, 'live_manifest', side_effect=manifest),
              patch.object(mini, 'get_client_id', return_value='fixture'),
              patch.object(mini, 'fetch_vod_meta', AsyncMock(side_effect=TimeoutError)),
              patch.object(mini, 'video_card', return_value='VOD') as card):
            record = await mini.MiniApp.selection(self.server, '123', self.record.expires)
        self.assertEqual((True, 606, [self.quality, shorter]), (record.live, record.duration, record.qualities))
        self.assertEqual(606, card.call_args.kwargs['live_duration'])

    async def test_large_range_and_manager_admission_and_shutdown(self):
        self.record.qualities.append(hls.Quality('large', 20_000_000, self.quality.url))
        await self.handle()
        params = dict(session=self.record.id, start=0, end=1000, quality=1)
        with patch.object(self.manager, 'status', return_value=video_fragments.MAINTENANCE):
            self.assertEqual(503, (await self.handle(True, **params)).status)
        self.manager.start.assert_not_called()
        self.manager.start.side_effect = hls.VideoError('busy')
        self.assertEqual(409, (await self.handle(True, **params)).status)
        self.assertIsNone(self.record.accepted)
        self.manager.start.side_effect = None
        self.assertEqual(200, (await self.handle(True, **params)).status)
        self.assertEqual((0, 1000), self.manager.start.call_args.args[2])
        await self.server.close()
        self.assertEqual(503, (await self.handle(True, **(params | {'session': 'other'}))).status)

    async def test_open_role_refresh_and_foreign_session_are_bound_to_signed_user(self):
        other = 8
        payload = dict(initData=signed(self.now, other), launch=mini.launch_value(TOKEN, other, '123'))
        self.server.selection.side_effect = [
            mini.Selection('a', self.now+60, 301, [self.quality], None),
            mini.Selection('b', self.now+60, 301, [self.quality], None),
        ]
        with patch.object(video_fragments.admin_access, 'role', side_effect=lambda owner: 'owner' if owner==7 else None):
            first = await self.handle()
            second = await self.handle(**payload)
            self.assertEqual(301, json.loads(first.body)['maxDuration'])
            self.assertEqual(300, json.loads(second.body)['maxDuration'])
            guessed = await self.handle(True, **payload, session='a', start=0, end=300, quality=0)
            self.assertEqual(409, guessed.status)
            self.manager.start.assert_not_called()
        with patch.object(video_fragments.admin_access, 'role', return_value='delegate'):
            self.assertEqual(301, json.loads((await self.handle(**payload)).body)['maxDuration'])
        self.manager.status.return_value = video_fragments.BUSY
        busy = await self.handle(**payload)
        self.assertEqual((409, {'error':video_fragments.BUSY,'canNotify':True}), (busy.status,json.loads(busy.body)))

    async def test_recovery_callbacks_require_current_private_message_and_user(self):
        key = 'e'*32
        self.server.controls[OWNER] = (12, key)
        self.manager.current = Mock(return_value={'id':key,'card':'VOD','interval':(0,120)})
        self.manager.abandon = Mock(return_value='Закрыта.')
        q = NS(data='ui:vstate:abandon:'+key,message=NS(message_id=12),answer=AsyncMock(),
               edit_message_text=AsyncMock())
        for user, chat, number in [(8,8,12),(7,-8,12),(7,7,11)]:
            q.message.message_id = number
            await mini.operation_callback(NS(callback_query=q,effective_chat=NS(id=chat,type='private'),
                                              effective_user=NS(id=user)),NS(application=self.app, bot=NS(edit_message_text=AsyncMock())))
        self.manager.abandon.assert_not_called()
        q.message.message_id = 12
        await mini.operation_callback(NS(callback_query=q,effective_chat=NS(id=7,type='private'),
                                          effective_user=NS(id=7)),NS(application=self.app, bot=NS(edit_message_text=AsyncMock())))
        self.manager.abandon.assert_called_once_with(7,7,key)
        self.assertNotIn(OWNER,self.server.controls)

    async def test_storyboard_is_loaded_only_for_an_authorized_existing_selection(self):
        with patch.object(storyboard, 'fetch_sprites', AsyncMock(return_value={'images': []})) as load:
            data = await self.handle()
            self.assertNotIn('storyboard', json.loads(data.body))
            async def get(session):
                return await self.server.handle(self.payload | {'session': session}, submit=False, sprites=True)
            self.assertEqual(409, (await get('incorrect')).status)
            load.assert_not_called()
            self.assertEqual(200, (await get('session')).status)
            self.assertEqual(200, (await get('session')).status)
            load.assert_awaited_once()

    def test_unknown_recovery_warns_about_late_delivery_before_retry_and_closed_only_releases(self):
        op = dict(id='1'*32, sending={'nonce': 'a'*12, 'next': 1},
                  interval=[0, 120], card='VOD', confirmed=[], total=1)
        text = mini.recovery_text(op)
        self.assertNotIn('Часть 1', text)
        self.assertIn('Часть 1', mini.recovery_text(dict(op, total=2)))
        paused = dict(op, sending=None, confirmed=[{'start': '0', 'end': '60'}], total=2)
        self.assertIn('Доставлено: 00:00:00 – 00:01:00. Частей: 1.', mini.recovery_text(paused))
        keyboard = mini.operation_actions(op).inline_keyboard
        self.assertIn('Telegram ещё может доставить файл', text)
        self.assertIn('Возможен дубликат', text)
        self.assertIn('риском дубликата', keyboard[0][0].text)
        self.assertRegex(keyboard[0][0].callback_data, mini.CONTROL_PATTERN)
        closed = dict(op, closed=True)
        self.assertIn('Видеослот остаётся защищённым', mini.recovery_text(closed))
        buttons = mini.operation_actions(closed).inline_keyboard
        self.assertEqual([['Освободить видеослот']], [[button.text for button in row] for row in buttons])

    async def test_progress_uses_number_only_when_known_and_refreshes_between_parts(self):
        progress = mini.Progress(NS(), OWNER, 'a'*32, 'VOD', (0, 120))
        progress.edit = AsyncMock()
        with patch.object(mini.time, 'monotonic', return_value=100):
            await progress.update('prepare', 0)
            self.assertIn('Получение и анализ сегментов видео', progress.text)
            await progress.update('send', 100)
            self.assertIn('Отправка видео', progress.text)
            await progress.update('send', 60, 1)
            self.assertIn('Отправка части 1', progress.text)
            await progress.update('prepare', 60, 2)
            self.assertIn('Получение и анализ сегментов части 2', progress.text)
        self.assertEqual(4, progress.edit.await_count)

    async def test_requested_pause_hides_action_and_stops_showing_prefetch(self):
        progress = mini.Progress(NS(), OWNER, 'a'*32, 'VOD', (0, 120))
        progress.edit = AsyncMock()
        await progress.update('send', None, 1, can_pause=True)
        self.assertEqual('⏸ Приостановить', progress.keyboard.inline_keyboard[0][0].text)
        await progress.update('prepare', 83, 2, next_part=True)
        await progress.show_pause_requested(NS(done=lambda: False))
        self.assertIsNone(progress.keyboard)
        self.assertIn('Отправка части 1', progress.text)
        self.assertIn('Пауза после отправки файла', progress.text)
        self.assertNotIn('части 2', progress.text)
        self.assertIsNone(progress.edit.await_args.args[1])

    async def test_overlap_shares_one_progress_card_without_invented_percentages(self):
        progress = mini.Progress(NS(), OWNER, 'a'*32, 'VOD', (0, 120))
        progress.edit = AsyncMock()
        await progress.update('send', None, 1)
        await progress.update('prepare', 83, 2, next_part=True)
        self.assertIn('Отправка части 1', progress.text)
        self.assertIn('83% диапазона', progress.text)
        await progress.update('mux', None, 2, next_part=True)
        self.assertIn('Сборка части 2', progress.text)
        self.assertNotIn('%', progress.text)
        await progress.update('promote', None, 2)
        self.assertNotIn('Отправка', progress.text)
        await progress.update('verify', None, 2, next_part=True)
        self.assertIn('Проверка части 2', progress.text)
        self.assertNotIn('%', progress.text)

    async def test_cancel_bound_to_owner_and_progress_message(self):
        task = NS(done=Mock(return_value=False))
        progress = NS(id='a' * 32, owner=OWNER, message=NS(message_id=20))
        self.server.job = progress, task
        q = NS(data='ui:vcancel:' + progress.id, message=NS(message_id=19), answer=AsyncMock())
        update = NS(callback_query=q, effective_chat=NS(type='private', id=OWNER),
                    effective_user=NS(id=OWNER))
        await mini.cancel_callback(update, NS(application=self.app))
        self.manager.cancel.assert_not_called()
        q.message.message_id = 20
        await mini.cancel_callback(update, NS(application=self.app))
        self.manager.cancel.assert_called_once_with(task)
        self.manager.cancel.return_value = False
        await mini.cancel_callback(update, NS(application=self.app))
        q.answer.assert_awaited_with('⚠️ Сейчас приостановить скачивание видео нельзя')
        task.done.return_value = True
        await mini.cancel_callback(update, NS(application=self.app))
        self.assertEqual(2, self.manager.cancel.call_count)

    async def test_progress_uses_real_cover_and_keeps_terminal_state_in_same_photo(self):
        for cover in (None, 'https://static-cdn.jtvnw.net/cf_vods/shard/key/thumb/thumb0-720x405.jpg'):
            message = NS(message_id=20, delete=AsyncMock())
            bot = NS(send_photo=AsyncMock(return_value=message), edit_message_caption=AsyncMock())
            task = asyncio.get_running_loop().create_future()
            task.set_result(video_fragments.SENT)
            await mini.Progress(bot, OWNER, 'a'*32, 'VOD', (0, 60), cover=cover).follow(task)
            sent = bot.send_photo.await_args.kwargs
            if cover:
                self.assertEqual(cover, sent['photo'])
            else:
                self.assertEqual('vod.png', sent['photo'].filename)
            self.assertIn('00:00:00 - 00:01:00', sent['caption'])
            self.assertEqual(20, bot.edit_message_caption.await_args.kwargs['message_id'])
            self.assertTrue(bot.edit_message_caption.await_args.kwargs['caption'].endswith('✅ Видео отправлено'))
            message.delete.assert_not_awaited()

    async def test_video_caption_uses_ready_and_unprocessed_card_and_actual_bounds(self):
        metadata = dict(channel='Twitch & Co', title='<VOD>', length_seconds=7200,
                        created_at='2026-12-03T00:04:00Z')
        from src.handlers.handlers_chat import direct_information_text
        from src.ui.ui_history import ready_offer_text

        stats = dict(messages=123, unique_users=42)
        for ready in (None, {'html_ref': 'https://example.org/chat'}):
            expected = (ready_offer_text(dict(ready, meta=metadata, stats=stats)) if ready
                        else direct_information_text(metadata, '123'))
            with patch('src.ui.html_file_action.lookup', return_value=ready), \
                 patch('src.database.db_results._payload', return_value=(
                     metadata, stats)):
                card = mini.video_card('123', metadata)
            progress = mini.Progress(NS(), OWNER, 'a' * 32, card, (5904, 5950))
            caption = progress.caption(Decimal('5883.999'), Decimal('5953.999'))
            self.assertIn('🟣 Twitch &amp; Co\n🎬 &lt;VOD&gt;', caption)
            self.assertIn('⏱ <code>02:00:00</code>', caption)
            self.assertIn('🗓 3 дек 2026 <code>00:04</code> UTC', caption)
            self.assertEqual(expected, card)
            self.assertEqual(2, card.count('<code>'))
            self.assertEqual(expected + '\n\n🎞️ Фрагмент <code>01:38:24 - 01:39:10</code>'
                             + '\n\n⏳ Подготовка видео', progress.message_text(progress.text))
            self.assertEqual(3, caption.count('<code>'))
            self.assertNotIn('https://', caption)
            self.assertNotIn('Ссылка на VOD', caption)
            self.assertEqual(bool(ready), '💬 123 • 👥 42' in caption)
            self.assertTrue(caption.endswith('\n\n🎞️ Фрагмент <code>01:38:03 - 01:39:13</code>'))

    async def test_slot_notice_acknowledgement_and_release_are_two_text_messages(self):
        self.manager.status.return_value = video_fragments.BUSY
        self.app.bot.send_message = AsyncMock(side_effect=[NS(message_id=42), NS(message_id=43)])
        self.app.bot.send_photo = AsyncMock()
        self.app.bot.edit_message_text = AsyncMock()
        self.app.bot.edit_message_caption = AsyncMock()
        try:
            first, second = await asyncio.gather(
                self.server.subscribe(8, self.manager), self.server.subscribe(8, self.manager))
            for response in (first, second):
                self.assertEqual(200, response.status)
                self.assertTrue(json.loads(response.body)['subscribed'])
            self.assertEqual(1, self.app.bot.send_message.await_count)
            self.assertEqual((42, False, None), self.server.waiters[8][1:])
            await self.server.check_waiters()
            self.manager.status.return_value = None
            self.manager.slot_ready.return_value = False
            await self.server.check_waiters()
            self.assertEqual(1, self.app.bot.send_message.await_count)
            self.manager.slot_ready.return_value = True
            await self.server.check_waiters()
            self.assertFalse(self.server.waiters)
            await self.server.check_waiters()
            messages = [call.kwargs for call in self.app.bot.send_message.await_args_list]
            self.assertEqual([mini.WAITING, mini.SLOT_OPEN], [m['text'] for m in messages])
            self.assertTrue(all(m['chat_id'] == 8 and m['disable_web_page_preview'] for m in messages))
            self.app.bot.send_photo.assert_not_awaited()
            self.app.bot.edit_message_text.assert_not_awaited()
            self.app.bot.edit_message_caption.assert_not_awaited()
        finally:
            await self.server.close()

    async def test_slot_notice_does_not_retry_uncertain_release_or_register_failed_subscription(self):
        self.manager.status.return_value = video_fragments.BUSY
        self.app.bot.send_message = AsyncMock(side_effect=[mini.TelegramError('failed'), NS(message_id=42),
                                                           mini.TelegramError('uncertain delivery')])
        try:
            failed = await self.server.subscribe(8, self.manager)
            self.assertEqual(503, failed.status)
            self.assertFalse(self.server.waiters)
            accepted = await self.server.subscribe(8, self.manager)
            self.assertTrue(json.loads(accepted.body)['subscribed'])
            self.manager.status.return_value = None
            await self.server.check_waiters()
            await self.server.check_waiters()
            self.assertFalse(self.server.waiters)
            self.assertEqual(3, self.app.bot.send_message.await_count)
            free = await self.server.subscribe(8, self.manager)
            self.assertEqual({'accepted': True, 'subscribed': False, 'message': mini.SLOT_OPEN}, json.loads(free.body))
            self.assertEqual(3, self.app.bot.send_message.await_count)
        finally:
            await self.server.close()

    async def test_saved_task_watcher_is_not_a_standalone_subscription(self):
        self.manager.status.return_value = video_fragments.BUSY
        self.server.waiters[8] = (time.monotonic() + mini.WAIT_TTL, 42, True, 'a'*32)
        self.app.bot.send_message = AsyncMock()
        reply = await self.server.subscribe(8, self.manager)
        self.assertEqual(409, reply.status)
        self.assertEqual(video_fragments.OWN_SAVED, json.loads(reply.body)['error'])
        self.assertEqual('a'*32, self.server.waiters[8][3])
        self.app.bot.send_message.assert_not_awaited()

    async def test_starting_own_task_cancels_wait_without_deleting_subscribed_message(self):
        self.server.waiters[8] = (time.monotonic() + mini.WAIT_TTL, 42, False, None)
        progress = NS(owner=8, operation_id='fixture', follow=AsyncMock())
        self.app.bot.delete_message = AsyncMock()
        self.app.bot.send_message = AsyncMock()
        self.server.track(progress, object())
        await self.server.check_waiters()
        self.assertFalse(self.server.waiters)
        self.app.bot.delete_message.assert_not_awaited()
        self.app.bot.send_message.assert_not_awaited()

    async def test_one_day_expiration_edits_only_current_standalone_waiting_cards(self):
        self.assertEqual(24 * 60 * 60, mini.WAIT_TTL)
        self.manager.active = True
        self.app.bot.edit_message_text = AsyncMock()
        expired = mini.time.monotonic() - 1
        self.server.waiters[8] = (expired, 21, False, None)
        self.server.waiters[9] = (expired, 22, True, 'a'*32)
        self.server.controls[9] = (22, 'a'*32)
        with patch.object(mini, 'render_card', AsyncMock()) as render:
            await self.server.check_waiters()
            await self.server.check_waiters()
            render.assert_not_awaited()
        self.app.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(21, self.app.bot.edit_message_text.await_args.kwargs['message_id'])
        self.assertEqual(mini.WAIT_EXPIRED, self.app.bot.edit_message_text.await_args.kwargs['text'])
        self.assertEqual((22, 'a'*32), self.server.controls[9])
        self.assertFalse(self.server.waiters)

    async def test_release_signal_wakes_waiter_without_active_polling(self):
        self.manager.active = True
        self.manager.status.return_value = video_fragments.BUSY
        delivered = asyncio.Event()
        def send(**_):
            delivered.set()
            return NS(message_id=31)
        self.app.bot.send_message = AsyncMock(side_effect=send)
        try:
            self.assertTrue(self.server.watch(8, 30, False))
            await asyncio.sleep(0)
            self.app.bot.send_message.assert_not_awaited()
            self.manager.active = False
            self.manager.status.return_value = None
            self.server.slot_released(None)
            await asyncio.wait_for(delivered.wait(), 1)
        finally:
            await self.server.close()

    async def test_closed_recover_reply_and_owner_resolution_keep_scopes_separate(self):
        own = dict(id='c'*32, closed=True, sending={'nonce':'1'*12, 'next':1}, settle_free=None,
                   card='Own VOD', interval=(0, 60), confirmed=[], total=2)
        foreign = dict(own, id='a'*32, owner=11, card='Foreign VOD')
        self.manager.own_checkpoint = Mock(return_value=own)
        self.manager.state = NS(read=Mock(return_value=foreign))
        self.manager.confirm = Mock(return_value='Часть подтверждена.')
        self.manager.status.return_value = video_fragments.OWN_SAVED
        self.manager.service_status = Mock(return_value=None)
        self.manager.bind_control = Mock()
        message = NS(reply_to_message=None, reply_text=AsyncMock(return_value=NS(message_id=10)))
        update = NS(effective_user=NS(id=OWNER), effective_chat=NS(id=OWNER, type='private'),
                    effective_message=message)
        context = NS(application=self.app, bot=self.app.bot, args=[])
        shown = NS(message=NS(message_id=21), message_id=21, photo=True)
        with patch.object(mini, 'render_card', AsyncMock(return_value=shown)) as render, \
             patch.object(mini, 'resolve_preview', AsyncMock(return_value=None)), \
             patch.object(mini.config, 'get_admin_user_id', return_value=OWNER):
            own['vod'] = '123'
            await mini.operation_command(update, context)
            render.assert_not_awaited()
            context.args = ['recover']
            await mini.operation_command(update, context)
            self.assertIn('Own VOD', render.await_args.args[2])
            self.assertIn('/video recover', render.await_args.args[2])
            context.args = ['resolve']
            await mini.operation_command(update, context)
            self.assertEqual(video_fragments.FENCED, message.reply_text.await_args.args[0])
            self.assertNotIn('Foreign VOD', str(message.reply_text.await_args))
            context.args = []
            message.reply_to_message = NS(video=True)
            await mini.operation_command(update, context)
            self.manager.confirm.assert_called_once_with(OWNER, OWNER, message.reply_to_message)

    async def test_idle_video_is_silent_even_with_foreign_work(self):
        message = NS(reply_to_message=None, reply_text=AsyncMock(), reply_photo=AsyncMock())
        update = NS(effective_user=NS(id=OWNER), effective_chat=NS(id=OWNER, type='private'),
                    effective_message=message)
        self.manager.own_checkpoint = Mock(return_value=None)
        self.manager.status.return_value = video_fragments.BUSY
        with patch.object(mini, 'render_card', AsyncMock()) as render:
            for args in ([], ['recover'], ['invalid']):
                await mini.operation_command(update, NS(application=self.app, bot=self.app.bot, args=args))
            render.assert_not_awaited()
        message.reply_text.assert_not_awaited()
        message.reply_photo.assert_not_awaited()

    async def test_legacy_hidden_checkpoint_controls_reformat_without_mutating(self):
        from src.ui.card_images import HIDDEN
        key = 'b'*32
        source = vodvod.source(fixture_identity(), 'a'*64)
        card = '<b>VodVod · @fixture_channel</b>\nА &amp; Б\n2026\nStream ID'
        op = dict(id=key, card=card, source=source, interval=(0,12), sending=None)
        self.manager.current = Mock(return_value=op)
        self.manager.abandon = Mock(return_value='Закрыта')
        self.manager.release = AsyncMock(return_value='Слот освобождён')
        self.manager.resume = Mock(return_value=object())
        for action in ('resume', 'abandon', 'release'):
            self.server.controls[OWNER] = (20, key)
            q = NS(data=f'ui:vstate:{action}:{key}', message=NS(message_id=20, photo=[object()]), answer=AsyncMock())
            with patch.object(mini, 'edit_surface', AsyncMock()) as edit, patch.object(self.server, 'track') as track:
                await mini.edit_operation(q, mini.CallbackReply(q), NS(bot=self.app.bot), OWNER, self.manager, self.server)
                if action == 'resume':
                    progress = track.call_args.args[0]
                    self.assertEqual(HIDDEN, progress.image)
                    text = progress.caption(0,12)
                else:
                    text = edit.await_args.args[3]
                self.assertIn('А &amp; Б', text)
                self.assertNotIn('VodVod', text)
                self.assertNotIn('Stream ID', text)
                self.assertEqual(card, op['card'])

    async def test_topic_link_follows_only_the_accepted_job_through_completion(self):
        self.app.bot.username = 'FixtureBot'
        op = dict(id='a'*32, owner=OWNER, chat=OWNER, topic_id=None)
        self.manager.operation = op
        self.manager.bind_control = Mock()
        progress = mini.Progress(self.app.bot, OWNER, 'job', 'VOD', (0, 12), server=self.server)
        progress.message = NS(message_id=20)
        task = asyncio.get_running_loop().create_future()
        self.server.track(progress, task)
        link = '<a href="https://t.me/FixtureBot/321">⚫️ Открыть тему</a>'
        for state in (None, 'creating'):
            op['topic_id'] = state
            self.assertNotIn('t.me/', progress.message_text('wait'))
        op['topic_id'] = 321
        self.assertNotIn(link, progress.caption(0, 4, 1))
        self.assertFalse(mini.topic_link(self.app.bot, OWNER + 1, op))
        self.assertFalse(mini.topic_link(self.app.bot, OWNER, dict(owner=OWNER, chat=OWNER)))
        with patch.object(mini, 'edit_surface', AsyncMock()) as edit:
            await progress.update('prepare', 0)
            self.assertIn(link, edit.await_args.args[3])
            self.manager.operation = dict(op, id='b'*32, topic_id=777)
            task.set_result(video_fragments.SENT)
            await progress.follow(task)
            self.assertEqual(1, edit.await_args.args[3].count(link))
            self.assertNotIn('777', edit.await_args.args[3])

    async def test_resume_keeps_topic_in_active_card(self):
        key = 'c'*32
        self.app.bot.username = 'FixtureBot'
        op = dict(id=key, owner=OWNER, chat=OWNER, topic_id=321, card='VOD', vod='123', interval=(0, 12))
        self.manager.current = Mock(return_value=op)
        self.manager.operation = dict(op)
        self.manager.resume = Mock(return_value=object())
        self.server.controls[OWNER] = (20, key)
        q = NS(data=f'ui:vstate:resume:{key}', message=NS(message_id=20), answer=AsyncMock())
        await mini.edit_operation(q, mini.CallbackReply(q), NS(bot=self.app.bot), OWNER, self.manager, self.server)
        progress, _ = self.server.job
        self.assertIn('https://t.me/FixtureBot/321', progress.message_text('⏳'))

    async def test_abandon_edits_photo_and_formats_busy_callback(self):
        key = 'a'*32
        q = NS(data=f'ui:vstate:abandon:{key}', message=NS(message_id=20, photo=[object()]))
        self.manager.current = Mock(return_value=dict(card='<b>VOD</b>', interval=(0, 120)))
        self.manager.abandon = Mock(side_effect=hls.VideoError(video_fragments.BUSY))
        context = NS(bot=self.app.bot)
        self.server.controls[OWNER] = (20, key)
        with patch.object(mini, 'edit_surface', AsyncMock()) as edit:
            q.answer = AsyncMock()
            await mini.edit_operation(q, mini.CallbackReply(q), context, OWNER, self.manager, self.server)
            q.answer.assert_awaited_once_with('⏳ Загрузчик сейчас занят')
            edit.assert_not_awaited()
            q.answer.reset_mock()
            self.manager.abandon.side_effect = None
            self.manager.abandon.return_value = '⚠️ Скачивание видео отменено'
            await mini.edit_operation(q, mini.CallbackReply(q), context, OWNER, self.manager, self.server)
            q.answer.assert_awaited_once_with()
            self.assertEqual('<b>VOD</b>\n📺 Максимальное качество\n\n' + mini.interval_line(0, 120) +
                             '\n\n⚠️ Скачивание видео отменено', edit.await_args.args[3])
            self.assertIs(edit.await_args.kwargs['photo'], True)
            self.assertIsNone(edit.await_args.args[4])
            self.app.bot.username = 'FixtureBot'
            self.manager.current.return_value.update(owner=OWNER, chat=OWNER, topic_id=321, confirmed=[{}])
            self.server.controls[OWNER] = (20, key)
            await mini.edit_operation(q, mini.CallbackReply(q), context, OWNER, self.manager, self.server)
            self.assertIn('https://t.me/FixtureBot/321', edit.await_args.args[3])

    async def test_saved_card_replaces_previous_after_success_and_recovers_on_release(self):
        key = 'a'*32
        self.app.bot.username = 'FixtureBot'
        self.manager.app = self.app
        op = dict(id=key, vod='123', card='VOD', interval=(0,120), sending=None, confirmed=[],
                  owner=OWNER, chat=OWNER, topic_id=321,
                  total=1, control={'message':20,'photo':True}, cover=None)
        self.manager.own_checkpoint = self.manager.current = Mock(return_value=op)
        self.manager.bind_control = Mock()
        self.manager.state = NS(can_park=Mock(return_value=True))
        self.manager.status.return_value = video_fragments.BUSY
        self.app.bot.edit_message_caption = AsyncMock()
        update = NS(effective_user=NS(id=OWNER), effective_chat=NS(id=OWNER,type='private'),
                    effective_message=NS(reply_to_message=None, message_thread_id=321))
        context = NS(application=self.app, bot=self.app.bot, args=[])
        shown = NS(message=NS(message_id=21), message_id=21, photo=True)
        with (patch.object(mini, 'render_card', AsyncMock(return_value=shown)) as render,
              patch.object(mini, '_delete', AsyncMock()) as retire):
            try:
                await mini.operation_command(update, context)
                self.assertIsNone(render.await_args.kwargs['reply_to'])
                self.assertIn('https://t.me/FixtureBot/321', render.await_args.args[2])
                markup = render.await_args.args[3]
                self.assertIn('⏳ Загрузчик сейчас занят', render.await_args.args[2])
                self.assertEqual([[mini.CANCEL]], [[b.text for b in row] for row in markup.inline_keyboard])
                self.assertEqual((21,key), self.server.controls[OWNER])
                retire.assert_awaited_once_with(self.app.bot,OWNER,20)
                self.manager.status.return_value = video_fragments.OWN_SAVED
                self.manager.slot_ready.return_value = False
                await self.server.check_waiters()
                self.app.bot.edit_message_caption.assert_not_awaited()
                self.manager.slot_ready.return_value = True
                await self.server.check_waiters()
                edit = self.app.bot.edit_message_caption.await_args.kwargs
                self.assertEqual(21,edit['message_id'])
                self.assertNotIn(video_fragments.BUSY, edit['caption'])
                self.assertEqual(mini.RESUME_VIDEO, edit['reply_markup'].inline_keyboard[0][0].text)
            finally:
                await self.server.close()

    async def test_safe_pause_edits_existing_progress_and_rebinds_controls(self):
        key='a'*32
        op=dict(id=key,interval=(0,60),card='VOD',sending=None,confirmed=[{'start':'0','end':'30'}],total=2)
        self.manager.own_checkpoint = self.manager.current=Mock(return_value=op)
        self.manager.bind_control=Mock()
        self.manager.status.return_value=video_fragments.OWN_SAVED
        progress=mini.Progress(self.app.bot,OWNER,'b'*32,'VOD',(0,60),server=self.server,operation_id=key)
        progress.message=NS(message_id=22)
        progress.photo=True
        self.app.bot.edit_message_caption=AsyncMock()
        done=asyncio.get_running_loop().create_future()
        done.set_result(video_fragments.PREPARATION_STOPPED)
        self.server.job=(progress,done)
        await progress.follow(done)
        result=self.app.bot.edit_message_caption.await_args.kwargs
        self.assertEqual(22,result['message_id'])
        self.assertIn('Скачивание видео приостановлено',result['caption'])
        self.assertIn('Доставлено',result['caption'])
        self.assertEqual([[mini.RESUME_VIDEO],[mini.CANCEL]],
                         [[b.text for b in row] for row in result['reply_markup'].inline_keyboard])
        self.assertEqual((22,key),self.server.controls[OWNER])

    async def test_follow_keeps_specific_failure_and_reconciliation_on_saved_card(self):
        cases = [
            ('Недостаточно доступной памяти. Продолжите позже через /video.',
             '⚠️ Недостаточно доступной памяти\n', None),
            ('Ошибка получения <Twitch>.\nСкачивание видео сохранено. Откройте /video.',
             '⚠️ Ошибка получения &lt;Twitch&gt;\n', None),
            (video_fragments.UNKNOWN, 'Если видео получено, ответьте', {'nonce':'a'*12,'next':2}),
        ]
        for result, expected, sending in cases:
            key='a'*32
            op=dict(id=key,interval=(0,60),card='VOD',sending=sending,confirmed=[{'start':'0','end':'30'}],total=2)
            self.manager.own_checkpoint = self.manager.current=Mock(return_value=op)
            self.manager.bind_control=Mock()
            self.manager.status.return_value=video_fragments.OWN_SAVED
            self.app.bot.edit_message_caption=AsyncMock()
            progress=mini.Progress(self.app.bot, OWNER, 'b'*32, 'VOD', (0,60), server=self.server, operation_id=key)
            progress.message=NS(message_id=22)
            progress.photo=True
            done=asyncio.get_running_loop().create_future()
            done.set_result(video_fragments._note(result, op))
            self.server.job=progress,done
            await progress.follow(done)
            text=self.app.bot.edit_message_caption.await_args.kwargs['caption']
            self.assertIn(expected,text)
            self.assertEqual(1,text.count('Доставлено:'))
            self.assertNotIn('Откройте /video',text)
            self.assertNotIn('Продолжите позже через /video',text)
            self.assertEqual(mini.stop_reason(result), self.manager.bind_control.call_args.kwargs['stop_reason'])

    async def test_follow_updates_newly_reopened_card_instead_of_retired_card(self):
        key = 'a'*32
        op = dict(id=key,interval=(0,60),card='VOD',sending=None,confirmed=[],total=2,
                  control={'message':23,'photo':True})
        self.manager.own_checkpoint = self.manager.current = Mock(return_value=op)
        self.manager.bind_control = Mock()
        self.manager.status.return_value = video_fragments.OWN_SAVED
        self.app.bot.edit_message_caption = AsyncMock()
        progress = mini.Progress(self.app.bot, OWNER, 'b'*32, 'VOD', (0,60),
                                 server=self.server, operation_id=key)
        progress.message = NS(message_id=22)
        progress.photo = True
        self.server.controls[OWNER] = (23,key)
        done = asyncio.get_running_loop().create_future()
        done.set_result('Недостаточно свободного места для видео.')
        self.server.job = progress,done
        await progress.follow(done)
        self.assertEqual([22,23], [call.kwargs['message_id'] for call in self.app.bot.edit_message_caption.await_args_list])
        self.assertIn('Недостаточно свободного места', self.app.bot.edit_message_caption.await_args.kwargs['caption'])
        self.manager.bind_control.assert_called_with(OWNER,key,None,False,stop_reason='Недостаточно свободного места для видео.')

    def test_escaped_caption_stays_within_photo_and_video_limits(self):
        metadata = dict(channel='&' * 120, title='"' * 180, length_seconds=4,
                        created_at='2026-12-03T00:04:00Z')
        with patch('src.ui.html_file_action.lookup', return_value=None):
            card = mini.video_card('123', metadata)
        progress = mini.Progress(NS(), OWNER, 'a' * 32, card, (0, 4))
        self.assertTrue(mini.caption_fits(progress.message_text('📤 Отправка видео в Telegram…')))
        self.assertIn('&amp;', card)
        self.assertIn('&quot;', card)
        self.assertIn('⏱ <code>00:00:04</code>', card)
        self.assertIn('<code>00:04</code> UTC', card)
        self.assertEqual(2, card.count('<code>'))

    def test_full_storyboard_is_not_truncated_by_an_atlas_count_limit(self):
        images = [f'123-high-{i}.jpg' for i in range(513)]
        spec = [dict(quality='high', count=513, interval=10, width=80, height=45,
                     cols=1, rows=1, images=images)]
        plan = storyboard.plan(spec, '123', 5120, sprites=True)
        self.assertEqual(images, plan['images'])

    async def test_storyboard_reuses_validated_manifest_without_fetching_atlases(self):
        vod = '123'
        url = f'https://{storyboard.OBSERVED_CDN}/abcd/storyboards/{vod}-info.json'
        spec = [dict(quality='high', count=6, interval=10, width=80, height=45, cols=2, rows=2,
                     images=[f'{vod}-high-0.jpg', f'{vod}-high-1.jpg'])]
        body = json.dumps(dict(data=dict(video=dict(id=vod, lengthSeconds=60, seekPreviewsURL=url))))
        response = AsyncMock()
        session = NS(post=Mock(return_value=response))
        with patch.object(storyboard, 'read_asset', AsyncMock(return_value=body)), \
             patch.object(storyboard, 'get_client_id', return_value='fixture'), \
             patch.object(storyboard, 'get_asset', AsyncMock(return_value=json.dumps(spec))) as asset:
            result = await storyboard.fetch_sprites(session, vod, 60, None)
            self.assertEqual(6, result['count'])
            self.assertEqual(url.rsplit('/', 1)[0] + '/123-high-1.jpg', result['images'][1])
            self.assertEqual(1, asset.await_count)
            spec[0]['images'][0] = '../other.jpg'
            asset.return_value = json.dumps(spec)
            self.assertIsNone(await storyboard.fetch_sprites(session, vod, 60, None))
