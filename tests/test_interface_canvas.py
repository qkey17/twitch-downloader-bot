import asyncio
import unittest

from tools.interface_canvas import build
from src.ui.ui_formatters import _fmt_dt_utc, _fmt_len, vod_date_html, vod_duration_html
from src.ui.ui_labels import DOWNLOAD_FRAGMENT


class InterfaceCanvasTests(unittest.TestCase):
    def test_time_markup_leaves_plain_consumers_and_unknown_values_intact(self):
        iso = '2026-10-30T06:04:00+06:00'
        self.assertEqual('30 окт 2026 00:04 UTC', _fmt_dt_utc(iso))
        self.assertEqual('30 окт 2026 <code>00:04</code> UTC', vod_date_html(iso))
        self.assertEqual('06:09:38', _fmt_len(22178))
        self.assertEqual('<code>06:09:38</code>', vod_duration_html(_fmt_len(22178)))
        self.assertEqual('—', vod_date_html(None))
        self.assertEqual('—', vod_duration_html('—'))

    def test_catalog_runs_offline_and_preserves_key_actions(self):
        data = asyncio.run(build.collect())
        cards = {card['id']: card for card in data['cards']}
        self.assertGreaterEqual(len(cards), 40)
        self.assertEqual(9, len(data['groups']))
        links = {(edge['start'],edge['target']) for edge in data['edges']}
        for route in (
            ('input.channel','list.loading','list.page','vod.offer-list','result.ready'),
            ('input.vod','vod.check','chat.download','chat.restore-new'),
            ('input.vod','vod.check','vod.offer-direct','chat.download','chat.restore-ready'),
            ('input.all','batch.all','batch.complete'), ('input.new','batch.all','batch.failed'),
            ('list.page','list.picker','list.picker-middle','list.picker-last','list.last'),
            ('vod.info','video.app','video.prepare','video.cancelled'),
            ('video.prepare','video.prepare-error'), ('video.prepare','video.send','video.error'),
        ):
            self.assertTrue(set(zip(route,route[1:])).issubset(links), route)
        self.assertTrue(all(not target.startswith('notice.') for _,target in links))
        from datetime import datetime
        for key in ('list.page','list.middle','list.last','list.single'):
            values = [row[0].rsplit(' UTC',1)[0] for row in cards[key]['buttons'] if row[0].endswith(' UTC')]
            from src.ui.ui_formatters import MONTHS_RU
            month = {name:index+1 for index,name in enumerate(MONTHS_RU)}
            dates = [datetime(int(y),month[m],int(d),*map(int,t.split(':'))) for d,m,y,t in map(str.split,values)]
            self.assertTrue(all(a>b for a,b in zip(dates,dates[1:])), key)
        self.assertEqual(3, len([row for row in cards['list.last']['buttons'] if row[0].endswith(' UTC')]))
        self.assertEqual([['25','26','27']], cards['list.picker-last']['buttons'][:1])
        for key in ('vod.info', 'vod.offer-list', 'vod.offer-direct', 'vod.offer-legacy'):
            self.assertIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        for key in ('vod.archive', 'vod.offer-public', 'result.ready', 'history.page', 'history.files', 'chat.download'):
            self.assertNotIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        self.assertIn('Вечерний эфир &lt; Q&amp;A', cards['vod.info']['text'])
        self.assertNotIn('<code>', cards['list.page']['buttons'][0][0])
        self.assertNotIn('https://telegram.org', cards['video.app']['frame'])
        for key in ('video.prepare', 'video.ready'):
            self.assertEqual(3, cards[key]['text'].count('<code>'))
