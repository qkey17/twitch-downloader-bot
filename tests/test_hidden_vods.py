"""Synthetic channel, Telegram, source and decoder boundaries."""
import asyncio
import json
import os
import shutil
import subprocess
import unittest
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from src import additional_video as extra, video_mini_app as mini, video_fragments
from src.handlers import handlers_vod_info as info
from src.twitch_api import videos, vodvod
from src.ui.card_images import HIDDEN
from src.ui.channel_image import ChannelImage
from src.vod_list import VodListBrowser, build_list, callback
from test_channel_vods import vod
from test_vodvod import fixture_identity, fixture_manifest, fixture_row


class HiddenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TCD_VODVOD_ENABLED='true'))
        self.enterContext(patch('src.config.get_admin_user_id', return_value=7))
        self.enterContext(patch('src.database.db_privileges.has_access', side_effect=lambda uid: uid == 8))
        self.identity = replace(fixture_identity(), login='channel', broadcaster_id='123')
        self.item = extra.HiddenVod(self.identity, 'A < Q&A')
        self.browser = VodListBrowser()
        self.enterContext(patch.object(videos, 'fetch_user_by_login', AsyncMock(
            return_value=videos.TwitchUser('123', 'channel', 'Channel'))))
        self.pages = self.enterContext(patch.object(videos, 'fetch_archive_vods', AsyncMock(return_value=([], None))))
        self.enterContext(patch('src.channel_archive.candidates', return_value=[]))
        self.enterContext(patch('src.channel_archive.confirmed', AsyncMock(return_value=[])))
        self.enterContext(patch('src.vod_list.stream_observation', AsyncMock(return_value=(None, 0))))
        self.metadata = self.enterContext(patch.object(vodvod, 'metadata', AsyncMock(
            return_value=[(self.identity, self.item.title)])))

    async def open(self):
        return await self.browser.open(None, 9, 'channel', 9, 10)

    async def go(self, view, action, index=None):
        return await self.browser.handle_callback(None, 9, callback(view, action, index), 9, 10)

    async def test_mixed_frontier_and_back(self):
        newer = [vod(i, title=self.item.title) for i in range(1, 7)]
        older = vod(7, created_at='2025-12-31T23:00:00Z')
        self.pages.side_effect = [(newer, 'next'), ([older], None)]
        view = await self.open()
        self.assertEqual(6, view.loaded)
        self.assertFalse(view.complete)
        second = await self.go(view, 'next')
        self.assertEqual((1, 2, 8), (second.page, second.page_count, second.loaded))
        self.assertEqual(['6', self.item.id, '7'], [v.id for v in second.items[5:]])
        self.assertEqual('⚫️ 1 янв 2026 00:00 UTC', build_list(second)[1].inline_keyboard[1][0].text)
        self.assertEqual('invalid', (await self.go(second, 'select', 6)).status)
        self.assertEqual(6, (await self.go(second, 'info', 6)).index)
        self.assertEqual(1, (await self.go(second, 'back')).page)
        self.metadata.assert_awaited_once()

    async def test_same_stream_wins_even_on_later_page(self):
        self.pages.side_effect = [([vod(i) for i in range(1, 7)], 'more'),
                                  ([vod(7, stream_id=self.identity.stream_id, created_at=self.identity.start)], None)]
        page = await self.go(await self.open(), 'next')
        self.assertEqual(7, page.loaded)
        self.assertEqual('7', page.items[-1].id)

    async def test_archive_match_is_unique_and_conflicting_ids_are_not_joined(self):
        archived = vod(71, created_at=self.identity.start, title='Unrelated title')
        with patch('src.channel_archive.confirmed', AsyncMock()) as confirmed:
            confirmed.return_value = [archived]
            self.assertEqual((replace(self.item, archive_id='71'),), (await self.open()).items)
            confirmed.return_value = [replace(archived, stream_id='987')]
            self.assertEqual(2, (await self.open()).loaded)
            confirmed.return_value = [replace(archived, stream_id=self.identity.stream_id,
                                              created_at='2026-01-01T00:00:04Z')]
            self.assertEqual((replace(self.item, archive_id='71'),), (await self.open()).items)
            confirmed.return_value = [archived, replace(archived, id='72')]
            ambiguous = await self.open()
            self.assertEqual(3, ambiguous.loaded)
            self.assertIn(self.item, ambiguous.items)

    async def test_combined_actions_protect_chat_and_preserve_video(self):
        from src.ui.ui_labels import CHAT_GENERIC, DOWNLOAD_HTML, BACK_TO_LIST
        from src.ui.html_file_action import _selection
        item = replace(self.item, archive_id='71')
        meta = dict(channel_id='123', title='Old title', length_seconds=12,
                    created_at=item.created_at, stream_id=item.stream_id)
        ready = dict(vod_id='71', id='a'*32, meta_json=json.dumps(meta),
                     html_ref='https://example.invalid/archived.html')
        bot = NS(id=42, token='fixture', local_mode=True)
        app = NS(bot=bot, bot_data={video_fragments.KEY: object()})
        server = mini.MiniApp(app, 'https://example.invalid/')
        app.bot_data[mini.KEY] = server
        context = NS(application=app, bot=bot)
        with patch.object(extra, 'preview', AsyncMock(return_value=None)) as preview, \
             patch.object(info, 'lookup', return_value=ready) as lookup, \
             patch('src.handlers.handlers_vod.HTML_PUBLISH_MODE', 'public'):
            for uid in (9, 7, 8):
                session = NS(owner_id=uid, token='a'*16, channel=NS(display_name='Channel', id='123'))
                message = NS(chat_id=uid, from_user=bot)
                text, kb, _ = await info.hidden_card(context, session, message, item, 'b'*16)
                actions = [row[0] for row in kb.inline_keyboard]
                if uid == 9:
                    self.assertEqual([mini.HIDDEN_DOWNLOAD, BACK_TO_LIST], [button.text for button in actions])
                    self.assertNotIn('Архив', text)
                    self.assertFalse(actions[0].web_app)
                    continue
                self.assertEqual([CHAT_GENERIC, DOWNLOAD_HTML, mini.HIDDEN_DOWNLOAD, BACK_TO_LIST],
                                 [button.text for button in actions])
                self.assertEqual(ready['html_ref'], actions[0].url)
                self.assertEqual(uid != 9, bool(actions[2].web_app))
                self.assertIn('Архив', text)
                message.reply_markup = kb
                update = NS(callback_query=NS(message=message, data=actions[1].callback_data),
                            effective_user=NS(id=uid))
                self.assertEqual(('71', ready['id']), _selection(update, context))
                update.effective_user.id = 55
                self.assertIsNone(_selection(update, context))
            self.assertEqual(2, preview.await_count)
            for unavailable in (None, dict(ready, meta_json=json.dumps(dict(meta, stream_id='1234')))):
                lookup.return_value = unavailable
                _, kb, _ = await info.hidden_card(context, session, message, item, 'c'*16)
                self.assertEqual([mini.HIDDEN_DOWNLOAD, BACK_TO_LIST], [r[0].text for r in kb.inline_keyboard])

    async def test_empty_primary_and_mismatched_broadcaster(self):
        self.assertEqual((self.item,), (await self.open()).items)
        self.metadata.return_value = [(replace(self.identity, broadcaster_id='999'), 'other')]
        self.assertEqual((), (await self.open()).items)

    async def test_reopening_channel_fetches_newly_confirmed_hidden_metadata(self):
        self.metadata.side_effect = [[], [(self.identity, self.item.title)]]
        first = await self.open()
        self.assertEqual((), first.items)
        self.assertTrue(first.complete)
        second = await self.open()
        self.assertEqual((self.item,), second.items)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(2, self.metadata.await_count)

    async def test_failure_slow_and_disabled_preserve_primary(self):
        self.pages.return_value = ([vod()], None)
        self.metadata.side_effect = OSError()
        self.assertEqual('1', (await self.open()).vod.id)
        async def stalled(*args):
            await asyncio.Event().wait()
        self.metadata.side_effect = stalled
        self.assertEqual('1', (await asyncio.wait_for(self.open(), 1.5)).vod.id)
        self.metadata.reset_mock()
        with patch.dict(os.environ, TCD_VODVOD_ENABLED='false'):
            self.assertEqual('1', (await self.open()).vod.id)
        self.metadata.assert_not_called()

    async def test_card_roles_and_private_launch(self):
        app = NS(bot=NS(token='fixture', local_mode=True), bot_data={video_fragments.KEY: object()})
        server = mini.MiniApp(app, 'https://example.invalid/')
        app.bot_data[mini.KEY] = server
        for uid, chat, allowed in [(7,7,True), (8,8,True), (9,9,False), (7,-10,False)]:
            session = NS(owner_id=uid, token='a'*16, channel=NS(display_name='Channel'))
            with patch.object(extra, 'preview', AsyncMock(return_value=ChannelImage(b'frame'))) as preview:
                text, kb, image = await info.hidden_card(NS(application=app), session, NS(chat_id=chat), self.item, 'b'*16)
                self.assertEqual(allowed, bool(preview.await_count))
                self.assertEqual(allowed, image != HIDDEN)
                self.assertIn('A &lt; Q&amp;A', text)
                self.assertNotIn(self.identity.stream_id, text)
                first, back = [b for row in kb.inline_keyboard for b in row]
                self.assertEqual('Скачать видео', first.text)
                self.assertEqual(allowed, bool(first.web_app))
                self.assertTrue(back.callback_data.endswith(':back'))
                if not allowed:
                    self.assertTrue(first.callback_data.endswith(':video'))
        self.assertEqual(2, len(server.hidden_launches))

    async def test_preview_range_and_rejection(self):
        i = self.identity
        response = NS(status=206, content_length=262144, headers={'Content-Range': 'bytes 0-262143/900000'},
                      content=NS(readexactly=AsyncMock(return_value=b'fixture')))
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        with patch.object(vodvod, 'resolve', AsyncMock(return_value=NS(public=False))) as resolve, \
             patch.object(vodvod, 'fetch_playlist', AsyncMock(return_value=fixture_manifest(i))):
            self.assertIsNone(await extra.preview(9, self.item))
            resolve.assert_not_called()
            self.assertEqual(b'fixture', await vodvod.preview_bytes(session, 7, i))
            self.assertTrue(session.get.call_args.args[0].endswith('/1-muted.ts'))
            self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
            self.assertEqual('bytes=0-262143', session.get.call_args.kwargs['headers']['Range'])
            response.status = 200
            self.assertIsNone(await vodvod.preview_bytes(session, 8, i))
            response.content.readexactly.assert_awaited_once_with(262144)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    async def test_synthetic_keyframe(self):
        ts = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                      'testsrc2=size=640x360:rate=25', '-t', '2', '-c:v', 'libx264',
                                      '-threads', '1', '-f', 'mpegts', 'pipe:1'])
        with patch.object(vodvod, 'preview_bytes', AsyncMock(return_value=ts[:262144])):
            image = await extra.preview(7, self.item)
            self.assertTrue(image.data.startswith(b'\xff\xd8'))

    def test_previous_checkpoint_presented_without_rewriting_it(self):
        card = '<b>VodVod · @channel</b>\nA &amp; B\n2026\nStream ID'
        op = dict(card=card, source=vodvod.source(self.identity, 'a'*64), sending=None, confirmed=[], interval=[0,12])
        text = mini.recovery_text(op)
        self.assertIn('A &amp; B', text)
        self.assertNotIn('VodVod', text)
        self.assertEqual(card, op['card'])


class MetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_record_with_pending_media_and_visibility_is_not_listed(self):
        from copy import deepcopy
        identity = fixture_identity()
        ready = fixture_row(identity)
        pending = deepcopy(ready)
        pending['Metadata'].update(Public={'Valid': False, 'Bool': False},
                                   BytesFound={'Valid': False, 'Bool': False},
                                   HlsDurationSeconds={'Valid': False, 'Float64': 0})
        with (patch.dict(os.environ, TCD_VODVOD_ENABLED='true'),
              patch.object(vodvod.hls, '_fetch', AsyncMock(side_effect=[json.dumps([pending]),
                                                                         json.dumps([ready])])) as fetch):
            self.assertEqual([], await vodvod.metadata(None, identity.login))
            self.assertEqual([identity], [record for record, _ in await vodvod.metadata(None, identity.login)])
            self.assertEqual(2, fetch.await_count)

    async def test_visibility_must_be_explicit_and_no_links_escape(self):
        i = fixture_identity()
        rows = []
        for n, flag in enumerate((False, True, None), 1):
            row = fixture_row(replace(i, stream_id=str(n), uuid=str(n)+i.uuid[1:]))
            row['Metadata']['Public'] = {'Valid': flag is not None, 'Bool': flag}
            rows.append(row)
        with patch.dict(os.environ, TCD_VODVOD_ENABLED='true'), \
             patch.object(vodvod.hls, '_fetch', AsyncMock(return_value=json.dumps(rows))) as fetch:
            result = await vodvod.metadata(None, i.login)
            self.assertEqual(['1'], [identity.stream_id for identity, _ in result])
            self.assertNotIn('m3u8', repr(result))
            fetch.assert_awaited_once()
