import asyncio
import unittest

from tools.interface_canvas import build
from src.ui.ui_formatters import _fmt_dt_utc, _fmt_len, vod_date_html, vod_duration_html, vod_metadata_text
from src.ui.result_preview import caption_fits
from src.ui.ui_keyboards import back_to_list_button, chat_link_button, create_chat_button, ready_chat_rows
from src.ui.ui_labels import BACK_TO_LIST, CHAT_GENERIC, CREATE_CHAT, DOWNLOAD_FRAGMENT, DOWNLOAD_HTML, RECREATE_CHAT, ready_chat_label
from src.workers.worker_progress import _build_progress_card


class InterfaceCanvasTests(unittest.TestCase):
    def test_time_markup_leaves_plain_consumers_and_unknown_values_intact(self):
        iso = '2026-10-30T06:04:00+06:00'
        self.assertEqual('30 окт 2026 00:04 UTC', _fmt_dt_utc(iso))
        self.assertEqual('30 окт 2026 <code>00:04</code> UTC', vod_date_html(iso))
        self.assertEqual('06:09:38', _fmt_len(22178))
        self.assertEqual('<code>06:09:38</code>', vod_duration_html(_fmt_len(22178)))
        self.assertEqual('—', vod_date_html(None))
        self.assertEqual('—', vod_duration_html('—'))

    def test_shared_metadata_preserves_escaping_and_optional_statistics(self):
        iso = '2026-10-30T06:04:00+06:00'
        expected = (
            '🟣 A&lt;&amp;\n🎬 B&gt;&amp;\n'
            '⏱ <code>06:09:38</code>\n🗓 30 окт 2026 <code>00:04</code> UTC'
        )
        self.assertEqual(expected, vod_metadata_text('A<&', 'B>&', '06:09:38', iso))
        self.assertEqual(expected.replace('38</code>', '38</code> • 💬 0 • 👥 0'),
                         vod_metadata_text('A<&', 'B>&', '06:09:38', iso, counts=(0, 0)))
        self.assertEqual('🟣 —\n🎬 Без названия\n⏱ —\n🗓 —', vod_metadata_text(None, None, '—', None))
        self.assertTrue(caption_fits(_build_progress_card(
            dict(channel='😺' * 121, title='😺' * 241, length_seconds=22178, created_at=iso),
            None, 1090, 47, True)))

    def test_shared_buttons_leave_identifiers_and_plain_labels_with_the_caller(self):
        for button, text, callback in (
            (back_to_list_button('ui:vi:fixture:back'), BACK_TO_LIST, 'ui:vi:fixture:back'),
            (create_chat_button('ui:chat:create:fixture'), CREATE_CHAT, 'ui:chat:create:fixture'),
        ):
            self.assertEqual((text, callback), (button.text, button.callback_data))
            self.assertNotIn('<code>', button.text)
        link = chat_link_button('https://example.com/chat')
        self.assertEqual((CHAT_GENERIC, 'https://example.com/chat'), (link.text, link.url))
        ready = {'meta': {'captured_during_live': True}}
        for open_data, retry_data in (('ui:chat:open:fixture', 'ui:chat:regen:fixture'),
                                      ('ui:ready:fixture', 'ui:result:regen:fixture')):
            rows = ready_chat_rows(ready, open_data, retry_data)
            self.assertEqual([[(ready_chat_label(ready), open_data)], [(RECREATE_CHAT, retry_data)]],
                             [[(button.text, button.callback_data) for button in row] for row in rows])

    def test_catalog_runs_offline_and_preserves_key_actions(self):
        data = asyncio.run(build.collect())
        cards = {card['id']: card for card in data['cards']}
        self.assertGreaterEqual(len(cards), 40)
        mixed = cards['list.mixed']['buttons']
        self.assertEqual(cards['list.page']['buttons'][0], mixed[0])
        self.assertEqual('⚫️ 29 окт 2026 14:15 UTC', mixed[1][0])
        for name in ('preview', 'fallback', 'free'):
            card = cards['vod.hidden-' + name]
            self.assertEqual([[DOWNLOAD_FRAGMENT], [BACK_TO_LIST]], card['buttons'])
            self.assertNotIn('VodVod', card['text'])
        self.assertEqual([[CHAT_GENERIC], [DOWNLOAD_HTML], [DOWNLOAD_FRAGMENT], [BACK_TO_LIST]], cards['vod.hidden-archive']['buttons'])
        self.assertEqual([[DOWNLOAD_FRAGMENT], [BACK_TO_LIST]], cards['vod.hidden-archive-free']['buttons'])
        self.assertIn(['Показать карточку чата'], cards['vod.offer-public']['buttons'])
        self.assertNotIn([RECREATE_CHAT], cards['vod.offer-public']['buttons'])
        self.assertNotIn('VodVod', cards['video.resume-hidden']['text'])
        self.assertIn('"canStoryboard": false', cards['video.app-hidden']['frame'])
        self.assertIn('"canStoryboard": true', cards['video.app-single']['frame'])
        self.assertEqual(9, len(data['groups']))
        links = {(edge['start'],edge['target']) for edge in data['edges']}
        for route in (
            ('input.channel','list.loading','list.page','vod.offer-list','result.ready'),
            ('input.vod','vod.check','chat.download','chat.restore-new'),
            ('input.vod','vod.check','vod.offer-direct','chat.download','chat.restore-ready'),
            ('input.history','history.page','history.legacy','history.files-legacy'),
            ('input.all','batch.all','batch.complete'), ('input.new','batch.all','batch.failed'),
            ('list.page','list.picker','list.picker-middle','list.picker-last','list.last'),
            ('vod.info','video.app','video.prepare','video.cancelled'),
            ('vod.live','video.app-live','video.prepare-live','video.send'),
            ('vod.offer-public','video.app-free','video.prepare'),
            ('video.send-first-part','video.send-pause-requested','video.resume'),
            ('video.prepare','video.prepare-error'), ('video.prepare','video.send','video.error'),
        ):
            self.assertTrue(set(zip(route,route[1:])).issubset(links), route)
        self.assertTrue(all(not target.startswith('notice.') for _,target in links))
        self.assertEqual('⏳ Загрузчик сейчас занят', cards['notice.video-busy']['text'])
        self.assertEqual('Бот не отправляет сообщение', cards['video.manage-idle']['text'])
        for key in ('video.wait', 'video.wait-expired', 'video.slot-open'):
            self.assertIsNone(cards[key]['image'])
        for key in ('help.public', 'help.premium', 'help.owner'):
            self.assertIsNone(cards[key]['image'])
            self.assertIn('<code>1,5\u00a0МиБ/с</code>', cards[key]['text'])
            self.assertEqual({'help.public':2, 'help.premium':3, 'help.owner':6}[key], cards[key]['text'].count('•'))
        self.assertEqual([['⭐️ Premium'], ['🛡️ Иммунитет'], ['📊 Ресурсы']], cards['admin.info']['buttons'])
        self.assertIn(('admin.info', 'admin.premium'), links)
        for section in ('immunity','resources'):
            self.assertIn(('admin.info', 'admin.'+section), links)
            self.assertIn('initData', cards['admin.'+section]['frame'])
        self.assertIn('REFRESH_MS = 2000', cards['admin.resources']['frame'])
        self.assertNotIn(('admin.premium', 'admin.info'), links)
        for key in ('admin.premium', 'admin.grant', 'admin.revoke', 'admin.list'):
            self.assertIn('initData', cards[key]['frame'])
            self.assertNotIn('https://telegram.org', cards[key]['frame'])
            self.assertIn('Активные Premium-пользователи', cards[key]['frame'])
            self.assertIn('search-form', cards[key]['frame'])
        self.assertIn('⚠️ Недостаточно доступной памяти\n', cards['video.resource-pause']['text'])
        self.assertNotIn('Сверьте чат', cards['video.resource-pause']['text'])
        self.assertIn('Сверьте чат', cards['video.reconcile']['text'])
        self.assertTrue(cards['video.abandoned']['image'])
        self.assertTrue(cards['video.abandoned']['text'].endswith('⚠️ Скачивание видео отменено'))
        self.assertNotIn('Доставлено:', cards['video.abandoned']['text'])
        from datetime import datetime
        for key in ('list.page','list.middle','list.last','list.single'):
            values = [row[0].rsplit(' UTC',1)[0] for row in cards[key]['buttons'] if row[0].endswith(' UTC')]
            from src.ui.ui_formatters import MONTHS_RU
            month = {name:index+1 for index,name in enumerate(MONTHS_RU)}
            dates = [datetime(int(y),month[m],int(d),*map(int,t.split(':'))) for d,m,y,t in map(str.split,values)]
            self.assertTrue(all(a>b for a,b in zip(dates,dates[1:])), key)
        self.assertEqual(3, len([row for row in cards['list.last']['buttons'] if row[0].endswith(' UTC')]))
        self.assertEqual([['25','26','27']], cards['list.picker-last']['buttons'][:1])
        for key in ('vod.info', 'vod.live', 'vod.offer-list', 'vod.offer-direct', 'vod.offer-public'):
            self.assertIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        for key in ('vod.archive', 'result.ready', 'history.page', 'history.files', 'chat.download'):
            self.assertNotIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        self.assertIn('Вечерний эфир &lt; Q&amp;A', cards['vod.info']['text'])
        self.assertNotIn('<code>', cards['list.page']['buttons'][0][0])
        self.assertNotIn('https://telegram.org', cards['video.app']['frame'])
        self.assertIn('Весь доступный VOD', cards['video.app-live-free']['frame'])
        self.assertIn('🔴 LIVE', cards['video.prepare-live']['text'])
        self.assertIn('Получение и анализ сегментов видео', cards['video.preparing']['text'])
        self.assertIn('Отправка видео', cards['video.send']['text'])
        self.assertTrue(cards['video.sent']['text'].endswith('✅ Видео отправлено'))
        self.assertIn('✅ Скачивание видео завершено\nДоставлено:', cards['video.complete']['text'])
        self.assertEqual('ℹ️ История пуста', cards['history.empty']['text'])
        self.assertNotIn('Часть 1', cards['video.ready']['text'])
        self.assertIn('Отправка части 1', cards['video.send-first-part']['text'])
        self.assertIn('Отправка части 1', cards['video.pipeline']['text'])
        self.assertIn('Сборка части 2', cards['video.pipeline']['text'])
        self.assertIn('ждёт освобождения места', cards['video.pipeline-wait']['text'])
        self.assertNotIn('%', cards['video.verify']['text'])
        self.assertIn('Получение и анализ сегментов части 2', cards['video.multi']['text'])
        self.assertNotIn('vod.format-legacy', cards)
        self.assertNotIn('vod.offer-legacy', cards)
        for key in ('history.legacy', 'history.files-legacy'):
            self.assertNotIn('Получить файлы', cards[key]['text'])
            self.assertEqual([['📁 Получить файлы'], ['🔗 Ссылка на VOD']], cards[key]['buttons'][:2])
        for key in ('video.prepare', 'video.ready', 'video.prepare-unprocessed', 'video.ready-unprocessed'):
            self.assertEqual(3, cards[key]['text'].count('<code>'))
            self.assertEqual(key in ('video.prepare', 'video.ready'), '💬' in cards[key]['text'])
            self.assertTrue(caption_fits(cards[key]['text']))
