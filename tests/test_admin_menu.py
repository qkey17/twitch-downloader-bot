"""Private routing and event-driven menu integration against temporary SQLite."""

import asyncio
import os
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Update
from telegram.error import NetworkError, RetryAfter
from telegram.ext import ApplicationHandlerStop

from src import telegram_menus, telegram_private
from src.database import db_privileges, db_telegram
from src.handlers import handlers_admin, handlers_cmd
from src.ui.ui_labels import STALE_ACTION_NOTICE
from test_delegated_admin import admin_fixture, invocation, isolated_privileges


class AdminMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        isolated_privileges(self)
        self.bot = NS(id=42, set_my_commands=AsyncMock(return_value=True),
                      delete_my_commands=AsyncMock(return_value=True), leave_chat=AsyncMock(return_value=True),
                      answer_callback_query=AsyncMock(return_value=True))
        self.app = NS(bot=self.bot, bot_data={})
        self.video = NS(menu_users=lambda: {8}, menu_video=lambda uid: uid == 8)
        self.menus = telegram_menus.Menus(self.app, self.video)

    def registered(self, uid):
        return next([command.command for command in call.args[0]] for call in
                    reversed(self.bot.set_my_commands.await_args_list)
                    if getattr(call.kwargs['scope'], 'chat_id', None) == uid)

    async def test_exact_help_and_intro(self):
        db_privileges.grant(9)
        public = (
            '•\u00a0Отправьте название канала, чтобы посмотреть список записей, '
            'либо прямую ссылку на запись, чтобы сразу её открыть.\n'
            '•\u00a0Скорость загрузки видео ≈ <code>1,5\u00a0МиБ/с</code>'
        )
        premium = public + '\n\n<b>Premium</b>\n•\u00a0Доступно скачивание фрагментов длиной более пяти минут.'
        admin = (
            premium + '\n\n<b>Admin</b>\n'
            '•\u00a0Для массовой обработки добавьте к названию канала один из двух атрибутов '
            '«<code>all</code>» или «<code>new</code>»:\n'
            '•\u00a0«<code>канал all</code>» — обработать все доступные записи, включая уже обработанные.\n'
            '•\u00a0«<code>канал new</code>» — обработать все ранее не обработанные записи.'
        )
        for user, expected in ((7, admin), (8, public), (9, premium)):
            update, context = invocation(self.app, user, [])
            await handlers_cmd.help_command(update, context)
            self.assertEqual(expected, update.effective_message.reply_text.await_args.args[0])
            await handlers_cmd.start_command(update, context)
            intro = update.effective_message.reply_text.await_args.args[0]
            self.assertEqual(user == 7, '<b>Admin</b>' in intro)
            self.assertNotIn('<b>Premium</b>', intro)
            self.assertNotIn('1,5\u00a0МиБ/с', intro)
            self.assertNotIn('•', intro)

    async def test_vodvod_help_only_for_current_premium_and_owner_when_enabled(self):
        db_privileges.grant(9)
        for flag, user, expected in (('true', 7, True), ('true', 9, True),
                                     ('true', 8, False), ('false', 7, False)):
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': flag}):
                update, context = invocation(self.app, user, [])
                await handlers_cmd.help_command(update, context)
                self.assertEqual(expected, '/vodvod канал' in update.effective_message.reply_text.await_args.args[0])
                await handlers_cmd.start_command(update, context)
                self.assertNotIn('/vodvod', update.effective_message.reply_text.await_args.args[0])
        db_privileges.revoke(9)
        with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}):
            update, context = invocation(self.app, 9, [])
            await handlers_cmd.help_command(update, context)
            self.assertNotIn('/vodvod', update.effective_message.reply_text.await_args.args[0])

    async def test_independent_scopes_and_restart_clean_up_no_longer_active_users(self):
        db_privileges.grant(9)
        await self.menus.sync()
        self.assertEqual(['help', 'video'], self.registered(8))
        self.assertEqual(['help', 'admin'], self.registered(7))
        self.assertEqual([('help', 'Как пользоваться ботом')],
                         [(c.command, c.description) for c in self.bot.set_my_commands.await_args_list[0].args[0]])
        self.assertIn(9, [getattr(call.kwargs['scope'], 'chat_id', None)
                          for call in self.bot.delete_my_commands.await_args_list])
        self.assertEqual([], db_telegram.dirty_scopes(0, 32))
        self.video.menu_users = lambda: {7}
        self.video.menu_video = lambda uid: uid == 7
        await telegram_menus.Menus(self.app, self.video).sync()
        self.assertEqual(['help', 'video', 'admin'], self.registered(7))
        self.assertIn(8, [getattr(call.kwargs['scope'], 'chat_id', None)
                          for call in self.bot.delete_my_commands.await_args_list])

    async def test_unchanged_private_scopes_do_not_write_commands_again(self):
        await self.menus.sync()
        self.menus.observe(9)
        await self.menus.sync()
        self.bot.set_my_commands.reset_mock()
        self.bot.delete_my_commands.reset_mock()
        for uid in (7, 8, 9):
            self.menus.request(uid)
        await self.menus.sync()
        self.bot.set_my_commands.assert_not_awaited()
        self.bot.delete_my_commands.assert_not_awaited()
        self.assertEqual([], db_telegram.dirty_scopes(0, 32))

    async def test_new_event_during_slow_write_reconciles_latest_state(self):
        await self.menus.sync()
        self.video.menu_video = lambda uid: uid in (7, 8)
        self.menus.request(7)
        set_commands = self.bot.set_my_commands
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return True

        set_commands.side_effect = delayed
        work = asyncio.create_task(self.menus.sync())
        await asyncio.wait_for(entered.wait(), 2)
        self.video.menu_video = lambda _: False
        self.menus.request(7)
        release.set()
        await work
        self.assertEqual([7], db_telegram.dirty_scopes(0, 32))
        await self.menus.sync()
        self.assertEqual([], db_telegram.dirty_scopes(0, 32))
        self.assertEqual(['help', 'admin'], self.registered(7))

    async def test_retry_after_keeps_scopes_for_recovery(self):
        await self.menus.sync()
        self.video.menu_video = lambda uid: uid == 7
        self.menus.request(7)
        self.bot.set_my_commands.side_effect = RetryAfter(4)
        with self.assertRaises(RetryAfter):
            await self.menus.sync()
        self.assertEqual([7], db_telegram.dirty_scopes(0, 32))

    async def test_admin_card_opens_mini_apps_and_old_callbacks_are_stale(self):
        panel, _ = admin_fixture(self.app)
        self.app.bot_data[handlers_admin.KEY] = panel
        update, context = invocation(self.app, 7, [])
        update.effective_chat.id = 7
        await handlers_admin.admin_command(update, context)
        title = update.effective_message.reply_text.await_args
        self.assertEqual('Администрирование', title.args[0])
        [[button], [immunity], [resources]] = title.kwargs['reply_markup'].inline_keyboard
        self.assertEqual('⭐️ Premium', button.text)
        for item, section in ((immunity,'immunity'),(resources,'resources')):
            self.assertIsNone(item.callback_data)
            self.assertEqual(f'https://example.invalid/admin/{section}?launch={panel.tool_launches[section]}', item.web_app.url)
        self.assertIsNone(button.callback_data)
        self.assertEqual(f'https://example.invalid/admin/?launch={panel.launch}', button.web_app.url)

        query = NS(data='ui:admin:premium:0123456789abcdef', answer=AsyncMock(), edit_message_text=AsyncMock())
        update.callback_query = query
        await handlers_admin.admin_callback(update, context)
        query.answer.assert_awaited_once()
        self.assertIn(STALE_ACTION_NOTICE, query.answer.await_args.args[0])
        query.edit_message_text.assert_not_awaited()
        update.effective_message.reply_text.assert_awaited_once()

        for chat_type, chat_id, user_id in (('group', -7, 7), ('private', 8, 8)):
            update.effective_chat = NS(type=chat_type, id=chat_id)
            update.effective_user.id = user_id
            await handlers_admin.admin_command(update, context)
        update.effective_message.reply_text.assert_awaited_once()

    def update(self, typ, family, *, chat_id=-88, sender=8):
        chat = {'id':chat_id,'type':typ}
        sender_data = {'id':sender,'is_bot':False,'first_name':'Fixture','username':'username'}
        bot_user = {'id':42,'is_bot':True,'first_name':'Bot'}
        message = {'message_id':1,'date':5,'chat':chat,'from':sender_data,'text':'/cancel'}
        if family == 'callback_query':
            body = {'id':'q','from':sender_data,'message':dict(message, **{'from':bot_user}),
                    'chat_instance':'fixture','data':'ui:history'}
        elif family == 'inline_callback':
            body = {'id':'q','from':sender_data,'inline_message_id':'none',
                    'chat_instance':'fixture','data':'ui:ready:12'}
            family = 'callback_query'
        elif family == 'my_chat_member':
            body = {'chat':chat,'from':sender_data,'date':5,
                    'old_chat_member':{'status':'left','user':bot_user},
                    'new_chat_member':{'status':'member','user':bot_user}}
        else:
            body = message
        return Update.de_json({'update_id':1, family:body}, self.bot)

    async def test_nonprivate_families_leave_without_profiles_or_personal_scopes(self):
        exits = telegram_private.Exits(self.bot)
        self.app.bot_data.update({telegram_private.KEY:exits, telegram_menus.KEY:self.menus})
        context = NS(application=self.app, bot=self.bot)
        for typ, family in (('group','message'), ('supergroup','edited_message'), ('group','callback_query'),
                            ('channel','channel_post'), ('channel','edited_channel_post'),
                            ('supergroup','my_chat_member'), ('private','inline_callback')):
            with self.subTest(typ=typ, family=family), self.assertRaises(ApplicationHandlerStop):
                await telegram_private.guard(self.update(typ, family), context)
        await asyncio.gather(*tuple(exits.pending.values()))
        self.bot.leave_chat.assert_awaited_once_with(-88)
        self.assertIsNone(db_telegram.profile(8))
        self.assertFalse(self.menus.pending)
        self.bot.answer_callback_query.assert_awaited()

    async def test_private_callback_and_real_sender_bind_profile_to_id(self):
        self.app.bot_data[telegram_menus.KEY] = self.menus
        context = NS(application=self.app, bot=self.bot)
        for family in ('message','callback_query'):
            await telegram_private.guard(self.update('private', family, chat_id=8), context)
        self.assertEqual('username', db_telegram.profile(8)['username'])
        self.assertEqual({8}, self.menus.pending)
        for chat_id, sender in ((9, 8), (8, 9)):
            with self.assertRaises(ApplicationHandlerStop):
                await telegram_private.guard(self.update('private','callback_query',chat_id=chat_id,sender=sender),context)
        self.assertIsNone(db_telegram.profile(9))

    async def test_leave_errors_never_open_group_routes(self):
        self.bot.leave_chat.side_effect = NetworkError('offline')
        exits = telegram_private.Exits(self.bot)
        self.app.bot_data[telegram_private.KEY] = exits
        with patch.object(telegram_private.asyncio, 'sleep', AsyncMock()):
            with self.assertRaises(ApplicationHandlerStop):
                await telegram_private.guard(self.update('channel','channel_post'),NS(application=self.app,bot=self.bot))
            await asyncio.gather(*tuple(exits.pending.values()))
        self.assertEqual(3, self.bot.leave_chat.await_count)
