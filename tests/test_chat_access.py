import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from src import chat_access as access
from src.ui.ui_keyboards import ready_chat_rows


class ChatAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_roles_and_visibility(self):
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        for role in (None, 'delegate', 'owner'):
            for visible in (True, False, None):
                with self.subTest(role=role, visible=visible), patch('src.admin_access.role', return_value=role), patch('src.chat_access.visibility', AsyncMock(return_value=visible)):
                    result = await access.read_notice(ctx, 5, '42')
                    expected = None if role or visible is True else access.UNAVAILABLE if visible is False else access.UNKNOWN
                    self.assertEqual(expected, result)

    async def test_exact_id_and_failures(self):
        app = SimpleNamespace(bot_data={'aiohttp': object()})
        for data, expected in (([], False), ([{'id': '42', 'user_id': '7', 'type': 'archive'}], True), ([{'id': '43', 'user_id': '7', 'type': 'archive'}], None), ([{'id': '42'}], None), (None, None)):
            with patch('src.twitch_api.videos._get_json', AsyncMock(return_value={'data': data})) as call:
                self.assertIs(expected, await access.visibility(app, '42'))
                call.assert_awaited_once_with(app.bot_data['aiohttp'], '/videos', {'id': '42'})
        with patch('src.twitch_api.videos._get_json', AsyncMock(side_effect=TimeoutError)):
            self.assertIsNone(await access.visibility(app, '42'))

    async def test_concurrent_checks_share_request(self):
        app = SimpleNamespace(bot_data={'aiohttp': object()})
        async def check(*args):
            await asyncio.sleep(0)
            return {'data': []}
        with patch('src.twitch_api.videos._get_json', AsyncMock(side_effect=check)) as call:
            self.assertEqual([False, False], await asyncio.gather(*(access.visibility(app, '42') for _ in range(2))))
            call.assert_awaited_once()

    async def test_public_proof_reused_and_privilege_never_cached(self):
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        with patch('src.admin_access.role', return_value=None) as role, patch('src.chat_access.visibility', AsyncMock(return_value=True)) as visible:
            action = access.ReadAccess(ctx, 7, '42')
            for _ in range(3):self.assertIsNone(await action())
            visible.assert_awaited_once()
            action.checked_at -= 6
            visible.return_value = False
            self.assertEqual(access.UNAVAILABLE, await action())
            self.assertEqual(2, visible.await_count)
        with patch('src.admin_access.role', return_value='delegate') as role, patch('src.chat_access.visibility', AsyncMock(return_value=False)) as visible:
            action = access.ReadAccess(ctx, 7, '42')
            self.assertIsNone(await action())
            self.assertIsNone(await action())
            visible.assert_not_awaited()
            role.return_value = None
            self.assertEqual(access.UNAVAILABLE, await action())
            self.assertEqual(access.UNAVAILABLE, await action())
            visible.assert_awaited_once()

    async def test_nonowner_regeneration_denied(self):
        with patch('src.admin_access.is_owner', return_value=False):
            self.assertEqual(access.OWNER_ONLY, await access.start_notice(None, 4, '42', True))
        self.assertEqual(['Показать карточку чата'], [row[0].text for row in ready_chat_rows({}, 'open', 'regen', owner=False)])


class RegistryAccessTests(unittest.IsolatedAsyncioTestCase):
    from test_result_registry import ResultRegistryTestCase as fixture
    setUp = fixture.setUp
    plan = fixture.plan
    publish = fixture.publish
    change = fixture.change

    async def test_first_creation_eviction_and_completed_live(self):
        import json
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={'aiohttp': object()}))
        with patch('src.admin_access.is_owner', return_value=False):
            self.assertIsNone(await access.start_notice(ctx, 8, '123456789'))
            plan = self.plan()
            self.publish(plan)
            plan.complete()
            plan.close()
            self.assertEqual(access.OWNER_ONLY, await access.start_notice(ctx, 8, plan.vod_id))
            metadata = dict(plan.meta, captured_during_live=True, capture_complete=False)
            self.change(plan.id, meta_json=json.dumps(metadata))
            video = {'id': plan.vod_id, 'user_id': '42', 'type': 'archive', 'stream_id': '1234'}
            with patch('src.twitch_api.videos._get_json', AsyncMock(return_value={'data': [video]})):
                for stream, allowed in (('', True), ('1234', False), (None, False)):
                    with patch('src.twitch_api.live.current_stream', AsyncMock(return_value=stream)):
                        self.assertEqual(allowed, await access.start_notice(ctx, 8, plan.vod_id) is None)
            self.change(plan.id, meta_json=json.dumps(dict(metadata, _evicted_html=True)))
            with patch('src.chat_access.visibility', AsyncMock(return_value=True)):
                self.assertIsNone(await access.start_notice(ctx, 8, plan.vod_id))
            with patch('src.chat_access.visibility', AsyncMock(return_value=None)):
                self.assertEqual(access.UNKNOWN, await access.start_notice(ctx, 8, plan.vod_id))
            self.change(plan.id, meta_json=json.dumps(plan.meta))
            plan.path().unlink()
            self.assertEqual(access.OWNER_ONLY, await access.start_notice(ctx, 8, plan.vod_id))

    async def test_publication_rejects_head_that_changed_after_authorization(self):
        from src.database import db_results as results
        plan = self.plan()
        self.publish(plan)
        plan.complete()
        plan.close()
        replacement = results.Publication(plan.vod_id, stable=True)
        self.addCleanup(replacement.close)
        replacement.authorized_previous_id = None
        with self.assertRaisesRegex(RuntimeError, 'generation changed'):
            replacement.reserve()
        self.assertEqual(plan.id, results.get_ready_result(plan.vod_id)['id'])
        self.assertTrue(plan.path().is_file())
