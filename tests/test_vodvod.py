import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from src import video_range_state
from src.twitch_api import video_hls as hls, vodvod


def fixture_identity(duration_ms=12_000, *, stream='987654321', uuid='01234567-1234-1234-1234-0123456789ab'):
    return vodvod.Identity(uuid, '123456', stream, 'fixture_channel', '2026-01-01T00:00:00Z', duration_ms)


def fixture_manifest(identity, durations=(4, 4, 4), *, prefix='a'*20):
    base = f'https://{vodvod.CDN}/{prefix}_{identity.login}_{identity.stream_id}_{identity.epoch}/chunked/'
    lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-PLAYLIST-TYPE:EVENT', '#EXT-X-ALLOW-CACHE:NO',
             '#EXT-X-MEDIA-SEQUENCE:0', '#EXT-X-TARGETDURATION:10']
    date = datetime.fromisoformat(identity.start.replace('Z', '+00:00')) + timedelta(seconds=2)
    for pos, duration in enumerate(durations):
        lines.extend([f'#EXT-X-PROGRAM-DATE-TIME:{date.isoformat()}', f'#EXTINF:{duration},',
                      f'{base}{pos}{"-muted" if pos == 1 else ""}.ts'])
        date += timedelta(seconds=duration)
    return ('\n'.join(lines + ['#EXT-X-ENDLIST'])+'\n').encode()


def fixture_row(identity):
    return dict(Link=f'/m3u8/{identity.stream_id}/{identity.epoch}/index.m3u8', Metadata=dict(
        ID=identity.uuid, StreamerID=identity.broadcaster_id, StreamID=identity.stream_id,
        StreamerLoginAtStart=identity.login, StartTime=identity.start, TitleAtStart='same title',
        Public={'Valid': True, 'Bool': False}, BytesFound={'Valid': True, 'Bool': True},
        HlsDurationSeconds={'Valid': True, 'Float64': identity.duration_ms/1000}))


class VodVodTests(TestCase):
    def test_catalog_preserves_independent_identity_and_duplicate_title(self):
        first = fixture_identity()
        second = fixture_identity(stream='987654322', uuid='11234567-1234-1234-1234-0123456789ab')
        raw = json.dumps([fixture_row(first), fixture_row(second)])
        records = vodvod.catalog_records(raw, first.login)
        self.assertEqual({first, second}, {r.identity for r in records})
        self.assertEqual({'same title'}, {r.title for r in records})
        self.assertTrue(all(r.public is False for r in records))
        self.assertEqual(vodvod.API + fixture_row(first)['Link'], vodvod.playlist_url(first, fixture_row(first)['Link']))
        for row in [fixture_row(first), fixture_row(second) | {'Link':'https://evil.invalid/x'},
                    fixture_row(second) | {'Link':fixture_row(first)['Link']}]:
            with self.subTest(row=row['Link']), self.assertRaises(hls.VideoError):
                vodvod.catalog_records(json.dumps([fixture_row(first), row]), first.login)
        unavailable = fixture_row(first)
        unavailable['Metadata']['BytesFound']['Bool'] = False
        self.assertEqual([], vodvod.catalog_records(json.dumps([unavailable]), first.login))
        enormous = json.dumps([fixture_row(first)]).replace('12.0', '1e999999')
        with self.assertRaises(hls.VideoError):
            vodvod.catalog_records(enormous,first.login)

    def test_strict_playlist_and_selected_index(self):
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        anchor = hashlib.sha256(manifest).hexdigest()
        index = vodvod.parse_selection(manifest, identity, anchor, 4, 12, 7)
        self.assertEqual(2, len(index))
        self.assertEqual((4*10**9, 12*10**9), (index[0].start, index[1].end))
        self.assertTrue(index[0].url.endswith('1-muted.ts'))
        self.assertIsNotNone(index.fetch)
        invalid = [manifest.replace(vodvod.CDN.encode(), b'evil.cloudfront.net'),
                   manifest.replace(b'/chunked/1-muted.ts', b'/chunked/0.ts'),
                   manifest.replace(b'/chunked/2.ts', b'/chunked/2.ts?x=1'),
                   manifest.replace(b'/chunked/2.ts', b'/chunked/%2e%2e/2.ts'),
                   manifest.replace(b'#EXT-X-ENDLIST', b''),
                   manifest.replace(b'#EXTINF:4,', b'#EXT-X-KEY:METHOD=AES-128,URI="https://evil.invalid/key"\n#EXTINF:4,'),
                   manifest.replace(b'#EXTINF:4,', b'#EXTINF:5,'),
                   manifest.replace(b'_987654321_', b'_987654322_'),
                   manifest.replace(b'https://', b'http://')]
        for bad in invalid:
            with self.subTest(bad=bad[:45]), self.assertRaises(hls.VideoError):
                vodvod.validate_playlist(bad, identity)
        with self.assertRaisesRegex(hls.VideoError, 'изменились'):
            vodvod.parse_selection(fixture_manifest(identity, prefix='b'*20), identity, anchor, 4, 12, 7)

    def test_fractional_duration_preserves_full_last_segment(self):
        identity = fixture_identity(12_501)
        manifest = fixture_manifest(identity, (4, 4, 4.501))
        index = vodvod.parse_selection(manifest, identity, hashlib.sha256(manifest).hexdigest(),
                                       0, identity.duration, 7)
        self.assertEqual(12*10**9+501_000_000, index[len(index)-1].end)

    def test_source_checkpoint_roundtrip_rejects_mixed_twitch_and_vodvod(self):
        identity = fixture_identity()
        source = vodvod.source(identity, hashlib.sha256(fixture_manifest(identity)).hexdigest())
        with tempfile.TemporaryDirectory() as directory:
            state = video_range_state.State(Path(directory))
            op = dict(version=1, id='a'*32, owner=7, chat=7, vod=None, duration=12, cursor=0,
                      source=source, confirmed=[], sending=None, settle_free=None)
            state.save(op)
            self.assertEqual(op, state.read())
            state.save(dict(op, vod='111'))
            with self.assertRaises(OSError):
                state.read()
            state.save(dict(op, source=dict(source, playlist_sha256='wrong')))
            with self.assertRaises(OSError):
                state.read()


class AccessTests(IsolatedAsyncioTestCase):
    async def test_disabled_and_nonowner_refuse_before_network(self):
        identity = fixture_identity()
        with (patch('src.config.get_admin_user_id', return_value=7),
              patch('src.database.db_privileges.has_access', return_value=False),
              patch.object(hls, '_fetch', AsyncMock()) as fetch):
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'false'}):
                with self.assertRaises(hls.VideoError):
                    await vodvod.catalog(None, 7, identity.login)
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}):
                with self.assertRaises(hls.VideoError):
                    await vodvod.catalog(None, 8, identity.login)
            fetch.assert_not_awaited()

    async def test_current_premium_is_required_for_direct_source_requests(self):
        identity = fixture_identity()
        record = vodvod.Record(identity, 'fixture', False, fixture_row(identity)['Link'])
        manifest = fixture_manifest(identity)
        # The existing registry returns false for anyone whose entitlement
        # ceased to be active, including a revoked or externally expired grant.
        for state, premium in (('active', True), ('ordinary', False),
                               ('revoked', False), ('expired', False)):
            with (self.subTest(state=state), patch('src.config.get_admin_user_id', return_value=7),
                  patch('src.database.db_privileges.has_access', return_value=premium),
                  patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}),
                  patch.object(hls, '_fetch', AsyncMock(side_effect=[manifest, 7])) as fetch):
                index = vodvod.parse_selection(manifest, identity, hashlib.sha256(manifest).hexdigest(), 0, 12, 8)
                if premium:
                    self.assertEqual(manifest, await vodvod.fetch_playlist(None, 8, record))
                    self.assertEqual(7, await index.fetch(None, index[0].url, 100, target=Mock()))
                else:
                    with self.assertRaises(hls.VideoError):
                        await vodvod.fetch_playlist(None, 8, record)
                    with self.assertRaises(hls.VideoError):
                        await index.fetch(None, index[0].url, 100, target=Mock())
                    fetch.assert_not_awaited()

    async def test_admitted_segment_transport_still_obeys_global_switch_and_scope(self):
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        admitted = Mock(return_value=True)
        index = vodvod.parse_selection(manifest, identity, hashlib.sha256(manifest).hexdigest(),
                                       0, 12, 8, accepted=admitted)
        with (patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}),
              patch.object(hls, '_fetch', AsyncMock(return_value=7)) as fetch):
            self.assertEqual(7, await index.fetch(None, index[0].url, 100, target=Mock()))
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'false'}):
                with self.assertRaises(hls.VideoError):
                    await index.fetch(None, index[0].url, 100, target=Mock())
            admitted.return_value = False
            with self.assertRaises(hls.VideoError):
                await index.fetch(None, index[0].url, 100, target=Mock())
            fetch.assert_awaited_once()

    async def test_relookup_and_authorization_bound_segment_transport(self):
        identity = fixture_identity()
        manifest = fixture_manifest(identity)
        with (patch('src.config.get_admin_user_id', return_value=7),
              patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'true'}),
              patch.object(hls, '_fetch', AsyncMock(side_effect=[json.dumps([fixture_row(identity)]), manifest, 8])) as fetch):
            record, source, quality = await vodvod.selection(None, 7, identity)
            self.assertEqual(identity, record.identity)
            self.assertEqual(identity, vodvod.source_identity(source))
            self.assertEqual((0, 0), (quality.bandwidth, quality.fps))
            index = vodvod.parse_selection(manifest, identity, source['playlist_sha256'], 0, 12, 7)
            target = Mock()
            self.assertEqual(8, await index.fetch(None, index[0].url, 100, target=target))
            self.assertEqual('VodVod', fetch.call_args.kwargs['provider'])
            before = fetch.await_count
            with self.assertRaises(hls.VideoError):
                await index.fetch(None, 'https://evil.cloudfront.net/1.ts', 100, target=target)
            with patch.dict(os.environ, {'TCD_VODVOD_ENABLED': 'false'}):
                with self.assertRaises(hls.VideoError):
                    await index.fetch(None, index[0].url, 100, target=target)
            self.assertEqual(before, fetch.await_count)

    async def test_source_access_denials_are_terminal_and_do_not_redirect(self):
        for status in (302, 401, 403, 404, 410, 429):
            response = Mock(status=status)
            manager = AsyncMock()
            manager.__aenter__.return_value = response
            session = Mock(request=Mock(return_value=manager))
            with self.subTest(status=status), self.assertRaises(hls.SourceAccessError):
                await hls._fetch(session, vodvod.API+'/fixture', 50, provider='VodVod')
            session.request.assert_called_once()
            self.assertFalse(session.request.call_args.kwargs['allow_redirects'])
            self.assertEqual(25, session.request.call_args.kwargs['timeout'].total)

    async def test_source_response_size_is_bounded_even_without_content_length(self):
        async def chunks(_):
            yield b'a'*32
            yield b'b'*32
        for length in (None,64):
            response=Mock(status=200,content_length=length,content=Mock(iter_chunked=chunks))
            manager=AsyncMock()
            manager.__aenter__.return_value=response
            session=Mock(request=Mock(return_value=manager))
            with self.subTest(length=length), self.assertRaises(hls.VideoError):
                await hls._fetch(session,vodvod.API+'/fixture',50,provider='VodVod')
            session.request.assert_called_once()
