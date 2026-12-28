"""Exercise privilege changes against temporary SQLite and synthetic Telegram/Twitch."""

import asyncio
import hmac
import json
import time
from urllib.parse import urlencode
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from telegram.error import Forbidden

from src import admin_access, admin_batch
from src.database import db_core, db_privileges, db_telegram
from src.video_mini_app import authenticate
from src.handlers import handlers_admin, handlers_input
from src.twitch_api import videos
from src.vod_scheduler import scheduler
import test_admin_batch as batches


def isolated_privileges(test):
    directory = test.enterContext(tempfile.TemporaryDirectory())
    test.enterContext(patch.object(db_core, 'DB_PATH', Path(directory) / 'app.sqlite3'))
    test.enterContext(patch.dict(os.environ, {'TCD_ADMIN_USER_ID': '7'}))
    db_core.init_db()


def invocation(app, user, args, chat='private'):
    message = NS(reply_text=AsyncMock())
    update = NS(effective_user=NS(id=user), effective_chat=NS(type=chat), effective_message=message)
    return update, NS(application=app, args=args, bot=getattr(app, 'bot', NS(get_chat=AsyncMock())))


def admin_fixture(app, *, get_chat=None):
    token = 'test-token'
    now = int(time.time())
    backend = NS(bot_data=app.bot_data, bot=NS(token=token, get_chat=get_chat or AsyncMock(
        side_effect=lambda uid: NS(type='private', id=uid, username=f'known_{uid}'))))
    panel = handlers_admin.AdminPanel(backend, 'https://example.invalid/admin/', authenticate, now-1)
    panel.reset()
    panel.owner = 7
    launch = panel.launch
    def signed(query_id, uid):
        fields = {'auth_date': str(now), 'user': json.dumps({'id': uid}), 'query_id': query_id}
        key = hmac.digest(b'WebAppData', token.encode(), 'sha256')
        payload = '\n'.join(f'{key}={value}' for key, value in sorted(fields.items()))
        fields['hash'] = hmac.digest(key, payload.encode(), 'sha256').hex()
        return urlencode(fields)

    async def call(action, *, session='first', uid=7, **kwargs):
        return await panel.handle(dict(initData=signed(session, uid), launch=launch, action=action) | kwargs)

    return panel, call


async def batch_request(app, user, text):
    update, context = invocation(app, user, [])
    update.message = update.effective_message
    update.message.text = text
    await handlers_input.text_input(update, context)
    return update.message.reply_text.await_args.args[0]


class PrivilegeCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        isolated_privileges(self)
        self.app = NS(bot_data={})

    async def test_panel_and_every_api_require_owner_and_latest_card(self):
        panel, call = admin_fixture(self.app)
        self.assertEqual({'status': 'ok'}, await call('open'))
        for action in ('list', 'lookup', 'confirm'):
            with self.assertRaisesRegex(handlers_admin.PanelError, 'expired'):
                await call(action, uid=8)
        with self.assertRaises(handlers_admin.PanelError) as denied:
            await call('lookup', query='9', initData='forged')
        self.assertEqual(403, denied.exception.status)
        with patch.dict(os.environ, {'TCD_ADMIN_USER_ID': '9'}):
            with self.assertRaisesRegex(handlers_admin.PanelError, 'expired'):
                await call('open')
        panel.reset()
        with self.assertRaisesRegex(handlers_admin.PanelError, 'expired'):
            await call('open')

    async def test_username_lookup_revalidates_and_commit_is_idempotent(self):
        db_telegram.observe(9, 'Known_9', time.time_ns())
        panel, call = admin_fixture(self.app)
        found = await call('lookup', query='@KNOWN_9')
        self.assertEqual('9', found['user']['id'])
        self.assertFalse(found['user']['premium'])
        with self.assertRaisesRegex(handlers_admin.PanelError, 'conflict'):
            await call('confirm', confirm='wrong')
        self.assertEqual('grant', found['operation'])
        result = await call('confirm', confirm=found['confirm'], user_id='10', operation='revoke')
        self.assertTrue(result['user']['premium'])
        self.assertFalse(db_privileges.has_access(10))
        self.assertEqual(result, await call('confirm', confirm=found['confirm']))
        self.assertEqual(2, panel.app.bot.get_chat.await_count)

    async def test_reassigned_missing_and_ambiguous_usernames_do_not_mutate(self):
        db_telegram.observe(9, 'name', time.time_ns())
        data = AsyncMock(side_effect=[NS(type='private', id=9, username='Name'),
                                     NS(type='private', id=9, username='new_name')])
        _, call = admin_fixture(self.app, get_chat=data)
        found = await call('lookup', query='name')
        with self.assertRaisesRegex(handlers_admin.PanelError, 'rename'):
            await call('confirm', confirm=found['confirm'])
        with self.assertRaisesRegex(handlers_admin.PanelError, 'unknown'):
            await call('lookup', query='name')
        db_telegram.observe(10, 'name', time.time_ns())
        db_telegram.observe(11, 'name', time.time_ns())
        with self.assertRaisesRegex(handlers_admin.PanelError, 'ambiguous'):
            await call('lookup', query='name')
        self.assertEqual([], db_privileges.list_users())

    async def test_numeric_unknown_and_existing_unreachable_delegate(self):
        get_chat = AsyncMock(side_effect=Forbidden('no access'))
        _, call = admin_fixture(self.app, get_chat=get_chat)
        with self.assertRaisesRegex(handlers_admin.PanelError, 'unknown'):
            await call('lookup', query='9')
        db_telegram.observe(9, None, time.time_ns())
        found = await call('lookup', query='9')
        self.assertTrue(found['user']['unavailable'])
        self.assertEqual('granted', (await call('confirm', confirm=found['confirm']))['status'])
        self.assertEqual(['9'], [user['id'] for user in (await call('list'))['users']])
        found = await call('lookup', query='9')
        self.assertTrue(found['user']['premium'])
        self.assertEqual('revoke', found['operation'])
        self.assertEqual('revoked', (await call('confirm', confirm=found['confirm']))['status'])
        self.assertEqual([], (await call('list'))['users'])
        owner = await call('lookup', query='7')
        self.assertEqual('owner', owner['status'])
        self.assertNotIn('confirm', owner)

    async def test_stale_preview_and_concurrent_confirmations(self):
        _, first = admin_fixture(self.app)
        before = await first('lookup', query='9')
        competing = await first('lookup', query='9', session='second')
        results = await asyncio.gather(
            first('confirm', confirm=before['confirm']),
            first('confirm', confirm=competing['confirm'], session='second'),
            return_exceptions=True)
        self.assertEqual('granted', results[0]['status'])
        self.assertEqual('conflict', results[1].code)
        self.assertEqual([9], db_privileges.list_users())

    async def test_list_is_paginated_without_cross_chat_data(self):
        for uid in range(10, 38):
            db_privileges.grant(uid)
        panel, call = admin_fixture(self.app)
        batch = await call('list')
        remainder = await call('list', after=batch['next'])
        self.assertEqual([str(uid) for uid in range(10, 38)],
                         [user['id'] for user in batch['users']+remainder['users']])
        self.assertIsNone(remainder['next'])
        panel.app.bot.get_chat.assert_not_awaited()

    async def test_invalid_owner_and_database_read_failure_deny_allvods_before_twitch(self):
        db_privileges.grant(9)
        for config, user in (('', 9), ('invalid', 9), ('7', 8), ('7', 9)):
            with self.subTest(config=config, user=user), patch.dict(os.environ, {'TCD_ADMIN_USER_ID': config}), \
                    patch.object(videos, 'fetch_user_by_login', AsyncMock()) as twitch, \
                    patch.object(db_privileges, 'has_access', side_effect=sqlite3.OperationalError) as lookup:
                result = await batch_request(self.app, user, 'channel all')
                self.assertEqual('⚠️ Команда недоступна', result)
                self.assertNotIn(admin_batch.KEY, self.app.bot_data)
                twitch.assert_not_awaited()
                lookup.assert_not_called()
        # The configured owner has access even when a delegate lookup would fail.
        with patch.object(db_privileges, 'has_access', side_effect=AssertionError('owner must not query')):
            self.assertEqual('owner', admin_access.role(7))

    async def test_premium_cannot_launch_or_use_existing_batch_callbacks(self):
        from src.ui.card_context import KEY as card_key

        db_privileges.grant(9)
        for suffix in ('all', 'new'):
            with patch.object(admin_batch, 'run_batch', AsyncMock()) as run:
                self.assertEqual('⚠️ Команда недоступна',
                                 await batch_request(self.app, 9, 'channel ' + suffix))
                run.assert_not_called()
                self.assertNotIn(admin_batch.KEY, self.app.bot_data)

        message = NS(chat_id=9, message_id=42)
        batch = NS(id='example', owner=9, closed=False, cancelled=False,
                   message=message, stop=unittest.mock.Mock())
        self.app.bot_data[admin_batch.KEY] = batch
        payload = admin_batch.BATCH_LIST + batch.id
        record = (payload, 'channel', False, asyncio.Lock())
        self.app.bot_data[card_key] = {(9, 9, 42): NS(expires=time.monotonic()+60,
                                                     data={admin_batch._LIST_FIELD: record})}
        context = NS(application=self.app)
        user = NS(id=9)
        cancel = NS(message=message, data=admin_batch.BATCH_CANCEL+batch.id, answer=AsyncMock())
        await admin_batch.batch_cancel_callback(NS(effective_user=user, callback_query=cancel), context)
        batch.stop.assert_not_called()
        old_list = NS(message=message, data=payload, answer=AsyncMock())
        with patch('src.handlers.handlers_channel_vods.open_batch_list', AsyncMock()) as browse:
            await admin_batch.batch_list_callback(NS(effective_user=user, callback_query=old_list), context)
            browse.assert_not_awaited()

    async def test_database_write_failure_does_not_stop_batch(self):
        db_privileges.grant(9)
        _, call = admin_fixture(self.app)
        found = await call('lookup', query='9')
        with patch.object(db_privileges, 'revoke', side_effect=sqlite3.OperationalError), \
             patch.object(admin_batch, 'stop_batch') as stop:
            with self.assertRaises(sqlite3.OperationalError):
                await call('confirm', confirm=found['confirm'])
            stop.assert_not_called()
        self.assertEqual([9], db_privileges.list_users())

    def test_init_is_additive_idempotent_and_grants_persist(self):
        with closing(db_core._connect()) as con, con:
            cache_id = con.execute(
                "INSERT INTO vod_cache (vod_id, fmt, vod_url, cached_at) VALUES ('1', 'html_online', 'test', 0)"
            ).lastrowid
            con.execute('INSERT INTO user_history (user_id, cache_id, processed_at) VALUES (9, ?, 0)', (cache_id,))
        db_core.init_db()  # Settle the already deployed legacy registry migration.
        with closing(db_core._connect()) as con, con:
            con.execute('DROP TABLE privileged_users')  # Fixture now has the pre-upgrade schema.
            before = list(con.iterdump())
        db_core.init_db()
        db_privileges.grant(9)
        db_core.init_db()
        self.assertTrue(db_privileges.has_access(9))
        with closing(db_core._connect()) as con:
            self.assertEqual(before, [line for line in con.iterdump() if 'privileged_users' not in line])


class Revocation(unittest.IsolatedAsyncioTestCase):
    for name in ('_setupAsyncioRunner', 'task', 'api', 'message', 'update', 'saved', 'publication',
                 'worker', 'context', 'request', 'entered', 'finish', 'cancel_all', 'asyncTearDown'):
        locals()[name] = getattr(batches.Lifecycle, name)

    def setUp(self):
        batches.Lifecycle.setUp(self)
        isolated_privileges(self)
        db_privileges.grant(9)
        submit = admin_batch.submit

        async def legacy_submit(*args):
            # Simulate work previously admitted by a release that allowed delegated batches.
            with patch.object(admin_batch, 'is_owner', return_value=True):
                return await submit(*args)

        self.enterContext(patch.object(admin_batch, 'submit', side_effect=legacy_submit))

    async def remove(self, call=None, found=None):
        if call is None:
            _, call = admin_fixture(self.app)
            found = await call('lookup', query='9')
        result = await call('confirm', confirm=found['confirm'])
        return {'revoked': '✅ Premium отозван',
                'batch': 'Premium отозван. Не удалось подтвердить остановку массовой обработки'}[result['status']]

    async def launch(self, records=None, *, owner=7):
        # Recreate an in-flight batch admitted by a previous version.
        with patch.object(admin_batch, 'is_owner', return_value=True):
            return await batches.Lifecycle.launch(self, records, owner=owner)

    async def denied(self):
        calls_before = self.fetch.await_count
        self.assertEqual('⚠️ Команда недоступна',
                         await batch_request(self.app, 9, 'channel new'))
        self.assertEqual(calls_before, self.fetch.await_count)

    async def test_revoke_during_twitch_loading_prevents_new_batch(self):
        loading = asyncio.Event()

        async def fetch(*args):
            loading.set()
            await asyncio.Event().wait()

        self.fetch.side_effect = fetch
        batch, _, _ = await self.launch(owner=9)
        self.assertEqual(9, batch.owner)
        await asyncio.wait_for(loading.wait(), 2)
        self.assertEqual('✅ Premium отозван', await asyncio.wait_for(self.remove(), 2))
        await self.denied()
        self.assertTrue(batch.task.done())
        self.assertFalse(self.started)

    async def test_revoke_claimed_batch_before_first_twitch_request(self):
        batch, _, source = await self.launch(owner=9)
        self.assertEqual('✅ Premium отозван', await self.remove())
        self.assertTrue(batch.task.cancelled())
        source.reply_text.assert_not_awaited()
        await self.denied()

    async def test_launch_racing_revocation_response_cannot_use_old_access(self):
        reply_started = asyncio.Event()
        release_reply = asyncio.Event()
        finish = handlers_admin.AdminPanel.finish

        async def wait_reply(panel, *args):
            result = await finish(panel, *args)
            reply_started.set()
            await release_reply.wait()
            return result

        self.enterContext(patch.object(handlers_admin.AdminPanel, 'finish', wait_reply))
        task = asyncio.create_task(self.remove())
        try:
            await asyncio.wait_for(reply_started.wait(), 2)
            await self.denied()
            self.assertNotIn(admin_batch.KEY, self.app.bot_data)
        finally:
            release_reply.set()
            await task

    async def test_revoke_waiting_item_does_not_run_it_or_stop_other_jobs(self):
        await self.request(8, '3')
        first = await self.entered('3')
        await self.request(9, '4')
        second = await self.entered('4')
        submitted = asyncio.Event()
        original_submit = admin_batch.submit

        async def submit(*args):
            job = await original_submit(*args)
            submitted.set()
            return job

        with patch.object(admin_batch, 'submit', side_effect=submit):
            batch, _, _ = await self.launch(self.vods[:2], owner=9)
            await asyncio.wait_for(submitted.wait(), 2)
        waiting = batch.current_job
        self.assertEqual('waiting', waiting.state)
        self.assertEqual('✅ Premium отозван', await asyncio.wait_for(self.remove(), 2))
        self.assertTrue(waiting.finished.is_set())
        self.assertFalse(first.cancelled or second.cancelled)
        await self.finish(first)
        await self.finish(second)
        self.assertEqual({'3', '4'}, set(self.started))

    async def test_revoke_running_batch_preserves_shared_participants_and_ordinary_jobs(self):
        batch, _, _ = await self.launch(self.vods[:2], owner=9)
        shared_job = await self.entered('2')
        await self.request(8, '2')
        await self.request(9, '3')
        ordinary = await self.entered('3')
        self.assertEqual('✅ Premium отозван', await asyncio.wait_for(self.remove(), 2))
        self.assertTrue(batch.task.done())
        self.assertFalse(shared_job.cancelled or ordinary.cancelled)
        self.assertTrue(any(p.active and p.owner == 8 for p in shared_job.participants.members.values()))
        self.assertFalse(any(p.active and p.owner == 9 for p in shared_job.participants.members.values()))
        await self.finish(shared_job)
        await self.finish(ordinary)
        self.assertEqual({'2', '3'}, set(self.ready))
        self.assertNotIn('1', self.started)

    async def test_revoke_during_commit_preserves_generation_and_duplicate_waits(self):
        batch, _, _ = await self.launch(self.vods[:2], owner=9)
        job = await self.entered('2')
        committed = asyncio.Event()
        release_commit = threading.Event()
        loop = asyncio.get_running_loop()
        publication = self.publications[0]
        original_complete = publication.complete.side_effect

        def complete():
            loop.call_soon_threadsafe(committed.set)
            if not release_commit.wait(5):
                raise TimeoutError('test commit did not release')
            return original_complete()

        publication.complete.side_effect = complete
        stopped = asyncio.Queue()
        original_stop = admin_batch.stop_batch

        def stop(app, user_id):
            task = original_stop(app, user_id)
            stopped.put_nowait(task)
            return task

        self.gates['2'].set()
        await asyncio.wait_for(committed.wait(), 2)
        try:
            _, call = admin_fixture(self.app)
            found = await call('lookup', query='9')
            with patch.object(admin_batch, 'stop_batch', side_effect=stop):
                first = asyncio.create_task(self.remove(call, found))
                self.assertIs(batch.task, await asyncio.wait_for(stopped.get(), 2))
                second = asyncio.create_task(self.remove(call, found))
                await asyncio.sleep(0)
                self.assertTrue(stopped.empty())
                await self.denied()
                self.assertFalse(first.done() or second.done() or job.cancelled)
                release_commit.set()
                self.assertEqual('✅ Premium отозван', await asyncio.wait_for(first, 2))
                self.assertEqual('✅ Premium отозван', await asyncio.wait_for(second, 2))
        finally:
            release_commit.set()
        self.assertIn('2', self.ready)
        self.assertNotIn('1', self.started)
        publication.complete.assert_called_once()

    async def test_revoke_reports_cleanup_failure_separately(self):
        batch, _, _ = await self.launch(self.vods[:2], owner=9)
        job = await self.entered('2')
        self.publications[0].close.side_effect = OSError('synthetic cleanup failure')
        called = asyncio.Event()
        original_stop = admin_batch.stop_batch

        def stop(app, user_id):
            task = original_stop(app, user_id)
            called.set()
            return task

        with patch.object(admin_batch, 'stop_batch', side_effect=stop):
            operation = asyncio.create_task(self.remove())
            await asyncio.wait_for(called.wait(), 2)
            self.gates['2'].set()
            self.assertEqual('Premium отозван. Не удалось подтвердить остановку массовой обработки',
                             await asyncio.wait_for(operation, 2))
        self.assertTrue(job.critical and batch.cleanup_failed)
        await self.denied()
        self.assertNotIn('1', self.started)

    async def test_revoke_leaves_another_owners_batch_and_cancel_is_owner_scoped(self):
        batch, _, _ = await self.launch(self.vods[:1], owner=7)
        job = await self.entered('1')
        self.assertEqual('✅ Premium отозван', await self.remove())
        notice = await self.cancel_all(9)
        self.assertEqual('ℹ️ Нет активных обработок', notice.reply_text.await_args.args[0])
        self.assertFalse(batch.cancelled or job.cancelled)
        await self.finish(job)
        await asyncio.wait_for(batch.task, 2)
