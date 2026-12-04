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
        self.assertEqual(8, len(data['groups']))
        for key in ('vod.info', 'vod.offer-list', 'vod.offer-direct', 'vod.offer-legacy'):
            self.assertIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        for key in ('vod.archive', 'vod.offer-public', 'result.ready', 'history.page', 'history.files', 'chat.download'):
            self.assertNotIn([DOWNLOAD_FRAGMENT], cards[key]['buttons'])
        self.assertIn('Вечерний эфир &lt; Q&amp;A', cards['vod.info']['text'])
        self.assertNotIn('<code>', cards['list.page']['buttons'][0][0])
        self.assertNotIn('https://telegram.org', cards['video.app']['frame'])
        for key in ('video.prepare', 'video.ready'):
            self.assertEqual(3, cards[key]['text'].count('<code>'))
