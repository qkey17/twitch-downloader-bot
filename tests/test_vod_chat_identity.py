"""Preservation of Replay metadata from the wire to the embedded viewer data."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from src.html_renderer import render_viewer_html
from src.twitch_api.meta import VodMeta
from src.viewer_data import decode_row
from src.workers import download_worker as worker
from test_viewer_data import payload


class VodChatIdentityTests(IsolatedAsyncioTestCase):
    def _setupAsyncioRunner(self):
        self._asyncioRunner = asyncio.Runner(loop_factory=asyncio.SelectorEventLoop)

    async def test_metadata_survives_download_spool_and_compact_html(self):
        author = {'id': '42', 'displayName': 'Shared', 'login': 'first'}
        exact = '2026-11-25T12:00:01.987654321Z'
        contributors = [author, author, dict(author, displayName='Renamed', login='renamed'),
                        dict(author, id='43', login='second'), {'displayName': 'Shared'},
                        {'displayName': 'Shared'}, None]
        nodes = [
            dict(id=f'm{index}', commenter=commenter, contentOffsetSeconds=1,
                 createdAt=exact if index == 0 else '2026-11-25T12:00:01.001Z',
                 message={'fragments': [{'text': 'identical'}]})
            for index, commenter in enumerate(contributors)
        ]
        del nodes[-1]['id'], nodes[-1]['createdAt']
        response = [{'data': {'video': {'comments': {
            'edges': [{'node': node} for node in nodes], 'pageInfo': {'hasNextPage': False},
        }}}}]
        context = SimpleNamespace(application=SimpleNamespace(bot_data={'aiohttp': object()}), user_data={})

        async def render(**kwargs):
            data = payload(render_viewer_html(kwargs['chat_rows'].iter_rows(), 't', 'c', 'v'))
            self.assertEqual('tcd-compact-v1', data['format'])
            rows = [decode_row(data, row) for row in data['rows']]
            self.assertEqual(['m0', 'm1', 'm2', 'm3', 'm4', 'm5', None],
                             [row.get('message_id') for row in rows])
            self.assertEqual(['42', '42', '42', '43', None, None, None],
                             [row.get('author_id') for row in rows])
            self.assertEqual(['Shared', 'Shared', 'Renamed', 'Shared', 'Shared', 'Shared', 'unknown'],
                             [row['user'] for row in rows])
            self.assertEqual(exact, rows[0]['created_at'])
            self.assertLess(rows[1]['created_at'], rows[0]['created_at'])
            self.assertEqual({'00:00:01'}, {row['t'] for row in rows})
            self.assertEqual({'identical'}, {row['text'] for row in rows})
            self.assertNotIn('created_at', rows[-1])
            self.assertNotIn('login', rows[-1])
            return [], 'synthetic.html'

        with (
            TemporaryDirectory(dir=Path(__file__).parent) as folder,
            patch.object(worker, 'OUT_DIR', folder),
            patch.object(worker, 'SPOOL_DIR', str(Path(folder) / 'spool')),
            patch.object(worker, 'get_client_id', return_value='synthetic'),
            patch.object(worker, 'fetch_vod_meta', AsyncMock(return_value=VodMeta('11', is_live=False))),
            patch.object(worker, 'make_progress_updater', return_value=AsyncMock()),
            patch.object(worker, 'build_html_result', side_effect=render),
            patch('src.twitch_api.fetch_page.gql_post_json', AsyncMock(return_value=response)) as request,
        ):
            _, stats, _, _ = await worker.download_and_send(context, 1, 2, 'vod', '11', 'html_online')
        self.assertEqual(7, stats['messages'])
        self.assertEqual(4, stats['unique_users'])
        request.assert_awaited_once()
