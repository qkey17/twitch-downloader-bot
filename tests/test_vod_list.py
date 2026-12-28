"""Active list/chat UI, synthetic services only; legacy UI tests stay intact."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from telegram.error import BadRequest

import test_channel_vods as cards
import test_channel_selection as selection
from src.vod_list import VodListBrowser, callback, build_list
from src.channel_browser import VodSelection
from src.handlers import handlers_chat as chat, handlers_input as inputs
from src.handlers import handlers_channel_vods as channel
from src.twitch_api.client import TwitchAPIError


def visible_vod_ids(view):
    _, keyboard = build_list(view)
    return [int(view.items[int(button.callback_data.rsplit(':', 1)[1])].id)
            for row in keyboard.inline_keyboard for button in row
            if ':info:' in button.callback_data]


class ListTests(unittest.IsolatedAsyncioTestCase):
    _setupAsyncioRunner = cards.ChannelVodsTests._setupAsyncioRunner
    asyncTearDown = cards.ChannelVodsTests.asyncTearDown
    task = cards.ChannelVodsTests.task

    def setUp(self):
        cards.ChannelVodsTests.setUp(self)
        self.browser = VodListBrowser(clock=lambda: self.now)

    async def open(self, count):
        records = [cards.vod(n+1) for n in range(count)]
        pages = [(records[n:n+100], str(n+100) if n+100 < count else None)
                 for n in range(0, count, 100)] or [([], None)]
        self.fetch_vods.side_effect = pages
        return await self.browser.open(self.http, 7, 'channel', 10, 20)

    async def go(self, view, action, number=None, owner=7, message=20):
        return await self.browser.handle_callback(self.http, owner, callback(view, action, number), 10, message)

    async def test_complete_counts_and_five_date_buttons(self):
        for count in (0, 1, 5, 6, 10, 11, 23, 25, 34, 100):
            with self.subTest(count=count):
                self.fetch_vods.reset_mock()
                view = await self.open(count)
                self.assertTrue(view.complete)
                self.assertEqual(count, view.loaded)
                self.assertEqual((count+4)//5, view.page_count)
                text, kb = build_list(view)
                self.assertNotIn('+', text)
                self.assertNotIn('+', str(kb))
                self.assertEqual('🟣 Channel' + ('\nℹ️ У канала нет опубликованных VODs' if count==0 else ''),text)
                self.assertEqual(0,text.count('UTC'))
                self.assertEqual(max(1, (count+99)//100), self.fetch_vods.await_count)
                if count:
                    rows = kb.inline_keyboard
                    self.assertEqual(min(count, 5)+(count > 5), len(rows))
                    for row in rows[:-1] if count > 5 else rows:
                        self.assertEqual(1, len(row))
                        self.assertEqual('2 янв 2026 03:04 UTC', row[0].text)
                        self.assertIn(':info:', row[0].callback_data)
                    if count > 5:
                        self.assertEqual(f'Стр. 1/{view.page_count}', rows[-1][0].text)
                    else:
                        self.assertTrue(all(':info:' in row[0].callback_data for row in rows))
                else:
                    self.assertIsNone(kb)

    async def test_page_grid_groups_selection_and_back_without_fetch(self):
        view = await self.open(100)
        view = await self.go(view, 'next')
        self.assertEqual(1, view.page)
        self.assertEqual('Стр. 2/20', build_list(view)[1].inline_keyboard[-1][1].text)
        grid = await self.go(view, 'pages')
        self.assertTrue(grid.grid)
        text, kb = build_list(grid)
        self.assertEqual('🟣 Channel', text)
        self.assertEqual(12, sum(b.text.isdigit() for row in kb.inline_keyboard for b in row))
        grid = await self.go(grid, 'group', 1)
        self.assertEqual(1, grid.group)
        view = await self.go(grid, 'page', 19)
        self.assertEqual(19, view.page)
        self.assertEqual('Стр. 20/20', build_list(view)[1].inline_keyboard[-1][-1].text)
        middle = await self.go(view, 'page', 12)
        self.assertEqual(['⬅️', 'Стр. 13/20', '➡️'], [b.text for b in build_list(middle)[1].inline_keyboard[-1]])
        view = await self.go(middle, 'page', 19)
        picked = await self.go(view, 'select', 99)
        self.assertIsInstance(picked, VodSelection)
        self.assertEqual('100', picked.vod_id)
        self.assertEqual('stale', (await self.go(view, 'select', 99)).status)
        view = await self.go(picked.view, 'back')
        self.assertEqual(19, view.page)
        self.assertEqual(1, self.fetch_vods.await_count)

    async def test_grid_shows_full_groups_and_final_partial_group(self):
        records = [cards.vod(n) for n in range(1, 201)]
        self.fetch_vods.side_effect = [(records[:100], 'A'), (records[100:], 'B'), ([], None)]

        def buttons(view):
            rows = build_list(view)[1].inline_keyboard
            numbers = [int(b.text) for row in rows for b in row if b.text.isdigit()]
            for row in rows:
                if row[0].text.isdigit():
                    self.assertLessEqual(len(row), 4)
            return numbers, {b.text:b.callback_data for row in rows for b in row}

        async def press(view, label):
            return await self.browser.handle_callback(self.http, 7, buttons(view)[1][label], 10, 20)

        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        view = await self.go(view, 'next')
        grid = await self.go(view, 'pages')
        for first, last, count in ((1, 12, 1), (13, 24, 2), (25, 36, 2), (37, 40, 3)):
            self.assertEqual(list(range(first, last + 1)), buttons(grid)[0])
            self.assertEqual(count, self.fetch_vods.await_count)
            self.assertEqual('🟣 Channel', build_list(grid)[0])
            if last != 40:
                grid = await press(grid, '➡️')
        self.assertNotIn('➡️', buttons(grid)[1])
        grid = await press(grid, '⬅️')
        self.assertEqual(list(range(25, 37)), buttons(grid)[0])
        back = await self.go(grid, 'back')
        self.assertFalse(back.grid)
        self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(back))
        self.assertEqual(3, self.fetch_vods.await_count)

    async def test_grid_retry_fills_the_selected_group_and_keeps_its_identity(self):
        records = [cards.vod(n) for n in range(1, 201)]
        self.fetch_vods.side_effect = [(records[:100], 'A'), TwitchAPIError('temporary'),
                                      (records[100:], None)]
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        grid = await self.go(view, 'pages')
        data = next(b.callback_data for row in build_list(grid)[1].inline_keyboard
                    for b in row if b.text == '➡️')
        failed = await self.browser.handle_callback(self.http, 7, data, 10, 20)
        self.assertTrue(failed.grid)
        self.assertEqual(1, failed.group)
        text, markup = build_list(failed)
        self.assertIn('Не удалось загрузить', text)
        self.assertEqual(list(range(13, 21)), [int(b.text) for row in markup.inline_keyboard
                                                for b in row if b.text.isdigit()])
        self.assertEqual('stale', (await self.browser.handle_callback(self.http, 7, data, 10, 20)).status)
        retry = next(b.callback_data for row in markup.inline_keyboard for b in row if b.text == 'Повторить')
        grid = await self.browser.handle_callback(self.http, 7, retry, 10, 20)
        self.assertEqual('A', self.fetch_vods.await_args.args[-1])
        self.assertEqual(1, grid.group)
        self.assertEqual(list(range(13, 25)), [int(b.text) for row in build_list(grid)[1].inline_keyboard
                                                for b in row if b.text.isdigit()])

    async def test_list_arrow_requires_a_confirmed_visible_next_record(self):
        for count in (4, 5, 6, 10, 11):
            with self.subTest(count=count):
                self.fetch_vods.reset_mock()
                records = [cards.vod(n) for n in range(1, count + 1)]
                self.fetch_vods.side_effect = [(records, 'A'), ([], None)]
                view = await self.browser.open(self.http, 7, 'channel', 10, 20)
                self.assertEqual(list(range(1, min(5, count) + 1)), visible_vod_ids(view))
                labels = [b.text for row in build_list(view)[1].inline_keyboard for b in row]
                self.assertEqual(count > 5, '➡️' in labels)
                self.assertEqual(2 if count <= 5 else 1, self.fetch_vods.await_count)
                if count == 6:
                    view = await self.go(view, 'next')
                    self.assertEqual([6], visible_vod_ids(view))
                    self.assertFalse(view.has_next)
                    self.assertEqual(2, self.fetch_vods.await_count)

    async def test_empty_pages_are_bounded_and_retry_keeps_the_cursor(self):
        records = [cards.vod(n) for n in range(1, 6)]
        self.fetch_vods.side_effect = [(records, 'A'), ([], 'B'), (records, 'C'),
                                      ([cards.vod(6, viewable='private')], None)]
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        self.assertEqual(3, self.fetch_vods.await_count)
        self.assertEqual('lookahead_budget', view.reason)
        self.assertEqual([1, 2, 3, 4, 5], visible_vod_ids(view))
        self.assertNotIn('➡️', [b.text for row in build_list(view)[1].inline_keyboard for b in row])
        view = await self.go(view, 'retry')
        self.assertEqual('C', self.fetch_vods.await_args.args[-1])
        self.assertTrue(view.complete)
        self.assertFalse(view.has_next)

    async def test_total_deadline_keeps_visible_items_and_allows_retry(self):
        async def fetch(_http, _id, cursor):
            if cursor is None:
                return [cards.vod(n) for n in range(1, 6)], 'A'
            await asyncio.Event().wait()
        self.fetch_vods.side_effect = fetch
        with patch('src.vod_list.LOOKAHEAD_SECONDS', .05):
            view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        self.assertEqual([1, 2, 3, 4, 5], visible_vod_ids(view))
        self.assertEqual('timeout', view.reason)
        self.assertTrue(view.can_retry)
        self.fetch_vods.side_effect = None
        self.fetch_vods.return_value = ([], None)
        view = await self.go(view, 'retry')
        self.assertTrue(view.complete)
        self.assertEqual('A', self.fetch_vods.await_args.args[-1])

    async def test_exact_page_picker_for_23_and_25_records(self):
        for count in (23,25):
            self.fetch_vods.reset_mock()
            view=await self.open(count)
            self.assertEqual(5,view.page_count)
            self.assertEqual('Стр. 1/5',build_list(view)[1].inline_keyboard[-1][0].text)
            view=await self.go(view,'pages')
            self.assertEqual(['1','2','3','4','5'],[b.text for row in build_list(view)[1].inline_keyboard for b in row if b.text.isdigit()])
            view=await self.go(view,'page',4)
            picked=await self.go(view,'select',20)
            view=await self.go(picked.view,'back')
            self.assertEqual(4,view.page)
            self.assertEqual(1,self.fetch_vods.await_count)

    async def test_continuation_fills_partial_page_before_moving_to_next_page(self):
        from src import channel_archive
        self.fetch_vods.side_effect = [([cards.vod(n) for n in range(1,7)],'C'), ([cards.vod(n) for n in range(7,12)],None)]
        with patch.object(channel_archive,'candidates',return_value=[]) as candidates:
            view = await self.browser.open(self.http,7,'channel',10,20)
            self.assertFalse(view.complete)
            self.assertEqual([1, 2, 3, 4, 5], visible_vod_ids(view))
            self.assertEqual('🟣 Channel', build_list(view)[0])
            self.fetch_vods.assert_awaited_once()
            self.fetch_vods.assert_awaited_once()
            view = await self.go(view,'next')
            self.assertTrue(view.complete)
            self.assertEqual(1, view.page)
            self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(view))
            picked = await self.go(view, 'select', 9)
            self.assertEqual('10', picked.vod_id)
            view = await self.go(picked.view, 'back')
            self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(view))
            view = await self.go(view, 'next')
            self.assertEqual([11], visible_vod_ids(view))
            self.assertFalse(view.has_next)
            self.assertEqual(2, self.fetch_vods.await_count)
            candidates.assert_called_once()

    async def test_large_list_crosses_old_page_and_record_limits(self):
        batches = [([cards.vod(n+1) for n in range(i*50,(i+1)*50)],
                    str(i) if i < 11 else None) for i in range(12)]
        self.fetch_vods.side_effect = batches
        view=await self.browser.open(self.http,7,'channel',10,20)
        self.assertEqual(50,view.loaded)
        self.assertIn('Стр. 1',str(build_list(view)[1]))
        for page in range(1,120):
            view=await self.go(view,'next')
            self.assertEqual(page,view.page)
        self.assertTrue(view.complete)
        self.assertFalse(view.has_next)
        self.assertEqual([str(n) for n in range(1,601)],[v.id for v in view.items])
        self.assertEqual(12,self.fetch_vods.await_count)
        view=await self.go(view,'prev')
        picked=await self.go(view,'select',590)
        view=await self.go(picked.view,'back')
        self.assertEqual(118,view.page)
        self.assertEqual(12,self.fetch_vods.await_count)

    async def test_foreign_stale_and_out_of_page_callbacks(self):
        view = await self.open(6)
        self.assertEqual('forbidden', (await self.go(view, 'select', 0, owner=8)).status)
        self.assertEqual('forbidden', (await self.go(view, 'next', message=21)).status)
        self.assertEqual('invalid', (await self.go(view, 'select', 5)).status)
        self.assertEqual('invalid', (await self.go(view, 'page', 2)).status)
        await self.go(view, 'next')
        self.assertEqual('stale', (await self.go(view, 'next')).status)

    async def test_one_page_does_not_open_page_picker(self):
        for count in (1, 2, 5):
            with self.subTest(count=count):
                view = await self.open(count)
                view = await self.go(view, 'pages')
                self.assertFalse(view.grid)
                text, keyboard = build_list(view)
                self.assertNotIn('Выберите страницу', text)
                self.assertEqual(count, len(keyboard.inline_keyboard))

    async def test_cycle_and_rate_limit_keep_loaded_records(self):
        self.fetch_vods.side_effect = [([cards.vod()], 'A'), ([cards.vod()], 'A')]
        view=await self.browser.open(self.http,7,'channel',10,20)
        view=await self.go(view,'next')
        self.assertEqual(('api_error','pagination'),(view.status,view.reason))
        self.assertFalse(view.has_next)
        self.assertFalse(view.can_retry)
        self.assertIsNotNone(build_list(view)[1])
        self.fetch_vods.side_effect = [([cards.vod()], 'A'), TwitchAPIError('SECRET',status=429,retry_after=1),
                                      ([cards.vod(2)],None)]
        view=await self.browser.open(self.http,7,'channel',10,20)
        view=await self.go(view,'next')
        self.assertEqual('rate_limited',view.status)
        self.assertIn('Повторить',str(build_list(view)[1]))
        self.assertNotIn('SECRET',build_list(view)[0])
        self.now += 2
        view=await self.go(view,'retry')
        self.assertTrue(view.complete)
        self.assertEqual(['1','2'],[v.id for v in view.items])

    async def test_concurrent_next_consumes_cursor_once_and_network_error_retries_it(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def fetch(http,channel,cursor):
            if cursor is None: return [cards.vod(n) for n in range(1, 7)], 'A'
            entered.set()
            await release.wait()
            raise TwitchAPIError('network failure')
        self.fetch_vods.side_effect=fetch
        original=await self.browser.open(self.http,7,'channel',10,20)
        self.assertEqual([1, 2, 3, 4, 5], visible_vod_ids(original))
        loading=self.task(self.go(original,'next'))
        await asyncio.wait_for(entered.wait(),1)
        self.assertEqual('stale',(await self.go(original,'next')).status)
        release.set()
        failed=await asyncio.wait_for(loading,1)
        self.assertEqual(2,self.fetch_vods.await_count)
        self.assertTrue(failed.can_retry)
        self.assertEqual([6], visible_vod_ids(failed))
        self.fetch_vods.side_effect=None
        self.fetch_vods.return_value=([cards.vod(n) for n in range(6, 12)], None)
        view=await self.go(failed,'retry')
        self.assertEqual('A',self.fetch_vods.await_args.args[-1])
        self.assertTrue(view.complete)
        self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(view))
        view=await self.go(view,'next')
        self.assertEqual([11], visible_vod_ids(view))
        self.assertEqual(3, self.fetch_vods.await_count)

    async def test_global_budget_preserves_pages_and_retries_after_idle_eviction(self):
        self.browser = VodListBrowser(max_metadata_bytes=5600, clock=lambda: self.now)
        holder_records = [cards.vod(n) for n in range(51, 61)]
        start = [cards.vod(n) for n in range(1, 7)]
        end = [cards.vod(n) for n in range(7, 12)]
        self.fetch_vods.side_effect = [(holder_records, None), (start, 'A'), (end, None), (end, None)]
        holder = await self.browser.open(self.http, 8, 'channel', 10, 21)
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        view = await self.go(view, 'next')
        self.assertEqual('list_memory', view.reason)
        self.assertEqual([6], visible_vod_ids(view))
        self.assertTrue(view.can_retry)
        self.assertTrue(self.browser.is_current(holder))
        self.assertIn('Недостаточно ресурсов', build_list(view)[0])
        view = await self.go(view, 'prev')
        self.assertEqual('🟣 Channel', build_list(view)[0])
        self.assertFalse(view.can_retry)
        view = await self.go(view, 'next')
        self.assertTrue(view.can_retry)
        self.now += 61
        view = await self.go(view, 'retry')
        self.assertEqual('A', self.fetch_vods.await_args.args[-1])
        self.assertTrue(view.complete)
        self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(view))
        self.assertFalse(self.browser.is_current(holder))
        self.assertLessEqual(sum(s.metadata_bytes for s in self.browser._sessions.values()), 5600)
        self.now += 601
        self.assertEqual(0, len(self.browser))

    async def test_large_interactive_archive_passes_old_record_and_cursor_caps(self):
        count = 13207
        view = await self.open(count)
        for first in range(1, count+1, 5):
            self.assertEqual(list(range(first, min(first+5, count+1))), visible_vod_ids(view))
            if first == 1001:
                self.assertEqual(200, view.page)
                grid = await self.go(view, 'pages')
                buttons = [int(b.text) for row in build_list(grid)[1].inline_keyboard for b in row if b.text.isdigit()]
                self.assertEqual(list(range(193, 205)), buttons)
                self.assertEqual('🟣 Channel', build_list(grid)[0])
                view = await self.go(grid, 'back')
                self.assertEqual([1001, 1002, 1003, 1004, 1005], visible_vod_ids(view))
                selected = await self.go(view, 'select', 1003)
                self.assertEqual('1004', selected.vod_id)
                view = await self.go(selected.view, 'back')
                self.now += 30
            if first + 5 <= count:
                self.assertTrue(view.has_next)
                view = await self.go(view, 'next')
        self.assertTrue(view.complete)
        self.assertFalse(view.has_next)
        self.assertEqual(133, self.fetch_vods.await_count)
        view = await self.go(view, 'prev')
        self.assertEqual(list(range(13201, 13206)), visible_vod_ids(view))
        self.assertEqual(133, self.fetch_vods.await_count)

    async def test_multiple_large_lists_share_one_budget(self):
        self.browser = VodListBrowser(max_metadata_bytes=900 * 1024, clock=lambda: self.now)
        records = [cards.vod(n) for n in range(1, 2001)]

        async def fetch(_, channel, cursor):
            start = int(cursor or 0)
            end = start+100
            return records[start:end], str(end) if end < len(records) else None

        self.fetch_vods.side_effect = fetch
        holder = await self.browser.open(self.http, 8, 'channel', 10, 21)
        holder = await self.go(holder, 'pages', owner=8, message=21)
        while not holder.at_last_group:
            holder = await self.go(holder, 'group', holder.group+1, owner=8, message=21)
        self.assertTrue(holder.complete)
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        view = await self.go(view, 'pages')
        while not view.at_last_group:
            view = await self.go(view, 'group', view.group+1)
        self.assertEqual('list_memory', view.reason)
        self.assertGreater(view.loaded, 500)
        before = len(view.items)
        self.assertTrue(self.browser.is_current(holder))
        self.assertLessEqual(sum(s.metadata_bytes for s in self.browser._sessions.values()), 900 * 1024)
        self.now += 61
        view = await self.go(view, 'retry')
        self.assertGreater(len(view.items), before)
        self.assertFalse(self.browser.is_current(holder))
        self.assertEqual(list(range(1, len(view.items)+1)), [int(vod.id) for vod in view.items])

    async def test_public_only_deduplication_and_empty_continuation(self):
        self.fetch_vods.side_effect = [
            ([cards.vod(1), cards.vod(2, viewable='private')], 'A'),
            ([], 'B'), ([cards.vod(1), cards.vod(3)], None)]
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        self.assertTrue(view.complete)
        self.assertEqual(['1', '3'], [v.id for v in view.items])
        self.assertEqual(3, self.fetch_vods.await_count)
        self.assertTrue(all(v.details()[0] and not hasattr(v, "url") for v in view.items))

    async def test_cancelled_loading_releases_owner_and_expired_load_cannot_return_list(self):
        entered = asyncio.Event()
        async def slow(*args):
            entered.set()
            await asyncio.Event().wait()
        self.fetch_vods.side_effect = slow
        task = self.task(self.browser.open(self.http, 7, 'channel', 10, 20))
        await asyncio.wait_for(entered.wait(), 1)
        self.assertEqual('busy', (await self.browser.open(self.http, 7, 'channel', 10, 20)).status)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.fetch_vods.side_effect = None
        self.fetch_vods.return_value = ([cards.vod()], None)
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        self.assertTrue(view.complete)
        self.now += 601
        self.assertEqual('expired', (await self.go(view, 'select', 0)).status)


class ChatTests(unittest.IsolatedAsyncioTestCase):
    _setupAsyncioRunner = selection.ChannelSelectionTests._setupAsyncioRunner
    setUp = selection.ChannelSelectionTests.setUp
    asyncTearDown = selection.ChannelSelectionTests.asyncTearDown
    context_for_user = selection.ChannelSelectionTests.context_for_user
    task = selection.ChannelSelectionTests.task
    message = selection.ChannelSelectionTests.message
    update = selection.ChannelSelectionTests.update
    ready_result = selection.ChannelSelectionTests.ready_result

    async def test_direct_input_starts_without_format_confirmation(self):
        for text in ('https://m.twitch.tv/videos/123456789', '123456789'):
            self.runner.reset_mock()
            message = self.message(text=text)
            await inputs.text_input(SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7)), self.context)
            await asyncio.gather(*self.tasks)
            await asyncio.sleep(0)
            self.runner.assert_awaited_once()
            self.assertNotIn('vod_pending', self.context.user_data)
            self.assertFalse(any(args and 'казуал' in args[0] for _, args, _ in self.messages))

    async def test_ready_offer_survives_route_completion_and_consumes_regen(self):
        self.ready.return_value = self.ready_result()
        message = self.message(text='123456789')
        await inputs.text_input(SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7)), self.context)
        prompt = self.messages[-1][0]
        kb = prompt.edit_text.await_args.kwargs['reply_markup']
        self.assertEqual(['Получить готовый чат', 'Обработать чат заново'], [r[0].text for r in kb.inline_keyboard])
        open_data, regen = [r[0].callback_data for r in kb.inline_keyboard]
        await chat.chat_callback(self.update(regen, prompt, owner=8), self.context)
        self.runner.assert_not_awaited()
        self.context.bot.edit_message_text.reset_mock()
        await chat.chat_callback(self.update(open_data, prompt), self.context)
        self.context.bot.send_message.assert_not_awaited()
        self.context.bot.edit_message_text.assert_awaited()
        await chat.chat_callback(self.update(open_data, prompt), self.context)
        self.context.bot.send_message.assert_not_awaited()
        await chat.chat_callback(self.update(regen, prompt), self.context)
        await chat.chat_callback(self.update(regen, prompt), self.context)
        self.runner.assert_not_awaited()  # Terminal text consumes the old actions too.
        await inputs.text_input(SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7)), self.context)
        prompt = self.messages[-1][0]
        regen = prompt.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        await chat.chat_callback(self.update(regen, prompt), self.context)
        await chat.chat_callback(self.update(regen, prompt), self.context)
        await asyncio.gather(*self.tasks)
        self.runner.assert_awaited_once()

    async def test_channel_ready_back_keeps_page_and_invalidates_choice(self):
        self.browser = VodListBrowser()
        self.app.bot_data[channel._STORE_KEY] = self.browser
        from src.twitch_api import videos
        videos.fetch_archive_vods.return_value = ([cards.vod(n+1) for n in range(6)], None)
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        view = await self.browser.handle_callback(self.http, 7, callback(view, 'next'), 10, 20)
        ready = self.ready_result() | {'vod_id': '6'}
        self.ready.return_value = ready
        message = self.message()
        await channel.channel_vods_callback(self.update(callback(view, 'select', 5), message), self.context)
        rows = message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
        regen, back = rows[1][0].callback_data, rows[2][0].callback_data
        await channel.channel_vods_callback(self.update(back, message), self.context)
        self.assertEqual('Стр. 2/2', message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[-1][1].text)
        await chat.chat_callback(self.update(regen, message), self.context)
        self.runner.assert_not_awaited()
        message.reply_text.assert_not_awaited()

    async def test_ready_back_preserves_memory_retry_and_cursor(self):
        await self.assert_ready_back_retries_continuation(memory_limit=True)

    async def test_ready_back_preserves_network_retry_and_cursor(self):
        await self.assert_ready_back_retries_continuation(memory_limit=False)

    async def assert_ready_back_retries_continuation(self, *, memory_limit):
        from src.twitch_api import videos

        self.browser = VodListBrowser(max_metadata_bytes=5600, clock=lambda: self.now)
        self.app.bot_data[channel._STORE_KEY] = self.browser
        start = [cards.vod(n) for n in range(1, 7)]
        end = [cards.vod(n) for n in range(7, 12)]
        failure = (end, None) if memory_limit else TwitchAPIError('temporary network failure')
        portions = [(start, 'A'), failure, (end, None)]
        if memory_limit:
            portions.insert(0, ([cards.vod(n) for n in range(51, 61)], None))
        videos.fetch_archive_vods.side_effect = portions
        if memory_limit:
            holder = await self.browser.open(self.http, 8, 'channel', 10, 21)
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        message = self.message()

        async def press(label, keyboard):
            button = next(b for row in keyboard.inline_keyboard for b in row if b.text == label)
            return await channel.channel_vods_callback(self.update(button.callback_data, message), self.context)

        def rendered():
            args = message.edit_text.await_args.kwargs
            return args['text'], args['reply_markup']

        await press('➡️', build_list(view)[1])
        text, keyboard = rendered()
        warning = 'Недостаточно ресурсов' if memory_limit else 'Не удалось загрузить следующую порцию'
        self.assertIn(warning, text)
        session = self.browser._sessions[view.session_id]
        self.assertEqual('A', session.cursor)
        self.ready.return_value = self.ready_result() | {'vod_id': '6'}
        vod_button = next(b for row in keyboard.inline_keyboard for b in row if ':info:' in b.callback_data)
        await channel.channel_vods_callback(self.update(vod_button.callback_data, message), self.context)
        rows = message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual('Получить готовый чат', rows[0][0].text)
        old_requests = videos.fetch_archive_vods.await_count
        back = rows[-1][0]
        await channel.channel_vods_callback(self.update(back.callback_data, message), self.context)
        self.assertEqual(old_requests, videos.fetch_archive_vods.await_count)
        self.assertEqual('A', session.cursor)
        text, keyboard = rendered()
        self.assertIn(warning, text)
        labels = [b.text for row in keyboard.inline_keyboard for b in row]
        self.assertIn('Повторить', labels)
        self.assertNotIn('➡️', labels)

        # Cached pages do not inherit the boundary warning.
        await press('⬅️', keyboard)
        text, keyboard = rendered()
        self.assertNotIn(warning, text)
        self.assertNotIn('Повторить', [b.text for row in keyboard.inline_keyboard for b in row])
        await press('➡️', keyboard)
        self.assertEqual(old_requests, videos.fetch_archive_vods.await_count)

        if memory_limit:
            self.now += 61  # The other session is now eligible for eviction.
        resumed = await press('Повторить', rendered()[1])
        self.assertEqual(old_requests+1, videos.fetch_archive_vods.await_count)
        self.assertEqual('A', videos.fetch_archive_vods.await_args.args[-1])
        self.assertTrue(resumed.complete)
        self.assertEqual([6, 7, 8, 9, 10], visible_vod_ids(resumed))
        labels = [b.text for row in rendered()[1].inline_keyboard for b in row]
        self.assertNotIn('Повторить', labels)
        self.assertIn('➡️', labels)
        if memory_limit:
            self.assertFalse(self.browser.is_current(holder))

    def legacy_open_update(self, message=None):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        message = message or self.message()
        message.chat_id = 7
        message.from_user = SimpleNamespace(id=self.context.bot.id)
        data = 'ui:result:open:123456789'
        message.reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton('Готовый чат', callback_data=data)]])
        return self.update(data, message)

    async def test_legacy_open_uses_ready_generation_and_history_without_format(self):
        self.ready.return_value = self.ready_result()
        with patch.object(chat.vod.config, 'HISTORY_ENABLED', True), patch.object(chat.vod.db, 'add_user_history') as history:
            await chat.legacy_open_callback(self.legacy_open_update(), self.context)
            history.assert_called_once_with(7, 1)
        options = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual('🔗 Ссылка на VOD', options['reply_markup'].inline_keyboard[-1][0].text)
        urls = [b.url for row in options['reply_markup'].inline_keyboard for b in row]
        self.assertEqual([self.ready_result()['html_ref'], 'https://www.twitch.tv/videos/123456789'], urls)
        self.assertEqual(7,options['chat_id']);self.assertEqual(20,options['message_id'])
        self.context.bot.edit_message_text.assert_awaited_once()
        self.metadata.assert_not_awaited()
        self.runner.assert_not_awaited()
        self.assertNotIn('vod_pending', self.context.user_data)

    async def test_legacy_missing_and_regen_never_restore_format(self):
        message = self.message()
        q = self.legacy_open_update(message)
        await chat.legacy_open_callback(q, self.context)
        q.callback_query.answer.assert_awaited_once_with('❌ Готовый чат недоступен. Выберите VOD заново.')
        message.edit_text.assert_not_awaited()
        self.ready.reset_mock()
        await inputs.input_menu_callback(self.update('ui:result:regen:123456789:0123456789abcdef', message), self.context)
        self.ready.assert_not_called()
        self.metadata.assert_not_awaited()
        self.runner.assert_not_awaited()

    async def test_list_open_sends_fresh_card_without_editing_offer(self):
        self.browser = VodListBrowser()
        self.app.bot_data[channel._STORE_KEY] = self.browser
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        self.ready.return_value = self.ready_result()
        message = self.message()
        await channel.channel_vods_callback(self.update(callback(view, 'select', 0), message), self.context)
        data = message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        self.context.bot.edit_message_text.reset_mock()
        await chat.chat_callback(self.update(data, message), self.context)
        self.context.bot.send_message.assert_not_awaited()
        self.assertIn('message_id',self.context.bot.edit_message_text.await_args.kwargs)
        message.reply_text.assert_not_awaited()
        self.context.bot.edit_message_text.assert_awaited()

    async def test_ready_disappeared_does_not_start_processing(self):
        self.ready.return_value = self.ready_result()
        message = self.message()
        await chat.prepare_chat(message, self.context, 7, '123456789', edit=True)
        data = message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        self.ready.return_value = None
        await chat.chat_callback(self.update(data, message), self.context)
        self.assertIn('недоступен', message.edit_text.await_args.args[0])
        self.runner.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()

    async def test_fresh_delivery_is_independent_of_offer_edit_errors(self):
        self.ready.return_value = self.ready_result()
        self.context.bot.edit_message_text.side_effect = BadRequest('Message is not modified')
        await chat.legacy_open_callback(self.legacy_open_update(), self.context)
        self.context.bot.edit_message_text.assert_awaited()
        self.context.bot.send_message.assert_not_awaited()
        self.context.bot.send_message.reset_mock()
        self.context.bot.edit_message_text.side_effect = BadRequest('Message cannot be edited')
        await chat.legacy_open_callback(self.legacy_open_update(self.message(21)), self.context)
        self.context.bot.send_message.assert_awaited_once()

    async def test_local_reference_is_not_exposed_as_telegram_url(self):
        self.ready.return_value = self.ready_result() | {'html_ref': 'file:///private/chat.html'}
        with patch.object(chat.vod, 'HTML_PUBLISH_MODE', 'local'):
            await chat.legacy_open_callback(self.legacy_open_update(), self.context)
        buttons = self.context.bot.edit_message_text.await_args.kwargs['reply_markup'].inline_keyboard[0]
        self.assertEqual(['https://www.twitch.tv/videos/123456789'], [b.url for b in buttons])

    async def test_channel_without_html_starts_in_existing_message(self):
        self.browser = VodListBrowser()
        self.app.bot_data[channel._STORE_KEY] = self.browser
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        message = self.message()
        data = callback(view, 'select', 0)
        await channel.channel_vods_callback(self.update(data, message), self.context)
        await channel.channel_vods_callback(self.update(data, message), self.context)
        await asyncio.gather(*self.tasks)
        self.runner.assert_awaited_once()
        message.reply_text.assert_not_awaited()
        self.assertFalse(self.browser.is_current(view))

    async def test_failed_task_creation_releases_slot_without_legacy_prompt(self):
        self.app.create_task.side_effect = RuntimeError('synthetic creation failure')
        message = self.message()
        with self.assertRaises(RuntimeError):
            await chat.prepare_chat(message, self.context, 7, '123456789', edit=True)
        self.assertNotIn('vod_global_operation', self.app.bot_data)
        self.assertFalse(self.context.user_data.get('vod_busy'))
        terminal = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual('Не удалось начать обработку. Выберите VOD заново.',terminal['text'])
        self.assertIsNone(terminal['reply_markup'])

    async def test_back_during_metadata_prevents_start(self):
        self.browser = VodListBrowser()
        self.app.bot_data[channel._STORE_KEY] = self.browser
        view = await self.browser.open(self.http, 7, 'channel', 10, 20)
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(*args):
            entered.set()
            await release.wait()
            return SimpleNamespace(length_seconds=60)
        self.metadata.side_effect = slow
        message = self.message()
        task = self.task(channel.channel_vods_callback(self.update(callback(view, 'select', 0), message), self.context))
        await asyncio.wait_for(entered.wait(), 1)
        session = self.browser._sessions[view.session_id]
        selected = self.browser._view(session)
        await channel.channel_vods_callback(self.update(callback(selected, 'back'), message), self.context)
        release.set()
        await asyncio.wait_for(task, 1)
        self.runner.assert_not_awaited()

    async def test_new_input_preserves_other_ready_offer_actions(self):
        self.ready.return_value = self.ready_result()
        await chat.prepare_chat(self.message(), self.context, 7, '123456789')
        prompt = self.messages[-1][0]
        regen = prompt.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        self.ready.side_effect = lambda vod_id: self.ready_result() if vod_id == '123456789' else None
        self.metadata.return_value = None
        await inputs.text_input(SimpleNamespace(message=self.message(text='999'), effective_user=SimpleNamespace(id=7)), self.context)
        await chat.chat_callback(self.update(regen, prompt), self.context)
        await asyncio.gather(*self.tasks)
        self.runner.assert_awaited_once()
