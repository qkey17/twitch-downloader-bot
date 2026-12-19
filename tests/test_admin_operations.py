"""Owner scopes, durable immunity and constant-cost resource metrics."""
import asyncio
from pathlib import Path
from aiohttp import web
import shutil
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from src import admin_operations as metrics
from src.database import db_privileges
from src.handlers import handlers_admin as admin
from tools import html_protection as policy
from test_delegated_admin import admin_fixture, isolated_privileges


class AdminOperationsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        isolated_privileges(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.policy = Path(directory.name).resolve()/'html-protected-channels.json'
        self.enterContext(patch.object(policy,'path',return_value=self.policy))
        self.panel, self.call = admin_fixture(NS(bot_data={'aiohttp': object()}))

    async def request(self, action, section='immunity', **kwargs):
        kwargs.setdefault('launch', self.panel.tool_launches[section])
        return await self.call(action, section=section, **kwargs)

    async def test_owner_only_and_bound_launches(self):
        for section, action in [('immunity','list'), ('immunity','confirm'), ('resources','metrics')]:
            for kwargs in ({'uid':8}, {'initData':'forged'}, {'launch':self.panel.launch}):
                with self.assertRaisesRegex(admin.PanelError,'expired'):
                    await self.request(action,section,**kwargs)
        with self.assertRaisesRegex(admin.PanelError,'expired'):
            await self.request('metrics','resources',launch=self.panel.tool_launches['immunity'])

    async def test_resource_api_reports_timing_only_for_successful_owner_request(self):
        data = {'section': 'resources', 'action': 'metrics', 'initData': 'fixture',
                'launch': self.panel.tool_launches['resources']}
        request = NS(content_type='application/json', query_string='', json=AsyncMock(return_value=data))
        with patch.object(self.panel, 'authenticate', return_value=(8, 'denied', float('inf'))):
            denied = await self.panel.api(request)
        self.assertEqual(403, denied.status)
        self.assertNotIn('Server-Timing', denied.headers)
        with patch.object(self.panel, 'authenticate', return_value=(7, 'owner', float('inf'))), \
                patch.object(metrics, 'resources', return_value={'disk': None}):
            allowed = await self.panel.api(request)
        self.assertEqual(200, allowed.status)
        self.assertEqual('no-store', allowed.headers['Cache-Control'])
        self.assertRegex(allowed.headers['Server-Timing'], r'^resources;dur=\d+\.\d$')

    async def test_tool_pages_require_the_current_section_launch(self):
        for section in ('immunity','resources'):
            route='/admin/'+section
            self.assertEqual(403,(await self.panel.page(NS(path=route,query={}))).status)
            self.assertEqual(403,(await self.panel.page(NS(path=route,query={'launch':self.panel.launch}))).status)
            request=NS(path=route,query={'launch':self.panel.tool_launches[section]})
            self.assertIsInstance(await self.panel.page(request),web.FileResponse)
        self.panel.reset()
        self.assertEqual(403,(await self.panel.page(request)).status)

    async def test_deletion_lease_blocks_policy_writes(self):
        with policy.locked(self.policy) as (_, revision):
            with self.assertRaises(OSError):
                policy.change(self.policy,'42',True,revision)
        self.assertEqual(set(),policy.read(self.policy)[0])

    async def test_search_add_repeat_rename_paginate_and_confirm_remove(self):
        lookup = AsyncMock(side_effect=[NS(id='42',login='original'), NS(id='42',login='renamed')])
        with patch.object(admin.videos,'fetch_user_by_login',lookup), \
                patch.object(admin.videos,'fetch_users_by_ids',AsyncMock(return_value={'42':'renamed'})):
            first = await self.request('lookup',query='original')
            self.assertEqual(set(),policy.read(self.policy)[0])
            await self.request('confirm',confirm=first['confirm'])
            revisions = policy.read(self.policy)
            await self.request('confirm',confirm=first['confirm'])
            self.assertEqual(revisions,policy.read(self.policy))
            second = await self.request('lookup',query='renamed')
            self.assertEqual({'id':'42','login':'renamed','protected':True},second)
            self.assertEqual([{'id':'42','login':'renamed'}],(await self.request('list'))['channels'])
            for uid in range(50,80):
                policy.change(self.policy,str(uid),True,policy.read(self.policy)[1])
            first_page=await self.request('list')
            next_page=await self.request('list',after=first_page['next'])
            self.assertEqual(31,len(first_page['channels']+next_page['channels']))
            preview=await self.request('remove',id='42')
            self.assertIn('42',policy.read(self.policy)[0])
            await self.request('confirm',confirm=preview['confirm'])
            self.assertNotIn('42',policy.read(self.policy)[0])
            self.assertEqual(30,len(policy.read(self.policy)[0]))

    async def test_concurrent_sessions_and_failed_write_preserve_policy(self):
        lookup=AsyncMock(side_effect=[NS(id='42',login='one'),NS(id='43',login='two')])
        with patch.object(admin.videos,'fetch_user_by_login',lookup):
            a=await self.request('lookup',query='one')
            b=await self.request('lookup',query='two',session='second')
            await self.request('confirm',confirm=a['confirm'])
            with self.assertRaisesRegex(admin.PanelError,'conflict'):
                await self.request('confirm',confirm=b['confirm'],session='second')
            self.assertEqual({'42'},policy.read(self.policy)[0])
            before=self.policy.read_bytes()
            preview=await self.request('remove',id='42')
            with patch.object(policy.os,'replace',side_effect=OSError('synthetic write error')):
                with self.assertRaises(OSError):
                    await self.request('confirm',confirm=preview['confirm'])
            self.assertEqual(before,self.policy.read_bytes())
            self.assertEqual([],list(self.policy.parent.glob('.html-protection-*')))
            with self.assertRaisesRegex(OSError, 'synthetic write error'):
                await self.request('confirm', confirm=preview['confirm'])
            self.assertEqual(before, self.policy.read_bytes())
            fresh = await self.request('remove', id='42')
            await self.request('confirm', confirm=fresh['confirm'])
            self.assertEqual(set(), policy.read(self.policy)[0])

    async def test_replayed_removal_cannot_undo_protection_restored_in_another_session(self):
        policy.change(self.policy, '42', True, policy.read(self.policy)[1])
        removal = await self.request('remove', id='42')
        removed = await self.request('confirm', confirm=removal['confirm'])
        self.assertEqual(set(), policy.read(self.policy)[0])
        lookup = AsyncMock(return_value=NS(id='42', login='renamed'))
        with patch.object(admin.videos, 'fetch_user_by_login', lookup):
            restore = await self.request('lookup', query='renamed', session='second')
        await self.request('confirm', confirm=restore['confirm'], session='second')
        restored = policy.read(self.policy)

        self.assertEqual(removed, await self.request('confirm', confirm=removal['confirm']))
        self.assertEqual({'42'}, restored[0])
        self.assertEqual(restored, policy.read(self.policy))

    async def test_premium_grant_and_revoke_with_an_open_immunity_confirmation(self):
        policy.change(self.policy, '42', True, policy.read(self.policy)[1])
        removal = await self.request('remove', id='42')
        grant = await self.call('lookup', query='9')
        self.assertEqual('granted', (await self.call('confirm', confirm=grant['confirm']))['status'])
        self.assertTrue(db_privileges.has_access(9))
        revoke = await self.call('lookup', query='9')
        self.assertEqual('revoked', (await self.call('confirm', confirm=revoke['confirm']))['status'])
        self.assertFalse(db_privileges.has_access(9))
        self.assertEqual({'42'}, policy.read(self.policy)[0])
        self.assertEqual({'status': 'ok'}, await self.request('confirm', confirm=removal['confirm']))
        self.assertEqual(set(), policy.read(self.policy)[0])

    async def test_cancelled_confirmation_shares_its_result_and_shutdown_drains_the_job(self):
        policy.change(self.policy, '42', True, policy.read(self.policy)[1])
        removal = await self.request('remove', id='42')
        committed = asyncio.Event()
        release = asyncio.Event()
        finish = self.panel.finish_immunity

        async def delayed(*args):
            result = await finish(*args)
            committed.set()
            await release.wait()
            return result

        with patch.object(self.panel, 'finish_immunity', AsyncMock(side_effect=delayed)) as operation:
            request = asyncio.create_task(self.request('confirm', confirm=removal['confirm']))
            try:
                await asyncio.wait_for(committed.wait(), 5)
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                retry = asyncio.create_task(self.request('confirm', confirm=removal['confirm']))
                await asyncio.sleep(0)
                shutdown = asyncio.create_task(self.panel.close())
                await asyncio.sleep(0)
                self.assertFalse(retry.done())
                self.assertFalse(shutdown.done())
            finally:
                release.set()

            self.assertEqual({'status': 'ok'}, await asyncio.wait_for(retry, 5))
            await asyncio.wait_for(shutdown, 5)
            operation.assert_awaited_once()
        self.assertEqual(set(), policy.read(self.policy)[0])


class ResourcesTests(unittest.TestCase):
    def test_memavailable_is_distinct_from_free_and_no_directory_walk(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/'meminfo'
            p.write_text('MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 700 kB\n',encoding='ascii')
            mem=metrics.memory(p)
        self.assertEqual(dict(total=1024000,used=307200,available=716800,free=102400),mem)
        app=NS(bot_data={metrics.video.KEY:NS(root=Path('video'))})
        with patch.object(metrics.config,'PUBLIC_HTML_DIR','public'), patch.object(metrics.config,'HTML_PUBLISH_MODE','public'), \
                patch.object(metrics.shutil,'disk_usage',return_value=NS(total=50,used=30,free=18)) as disk, \
                patch.object(metrics,'memory',return_value=mem), \
                patch.object(metrics.video,'_disk_paths',return_value=(Path('video'),)), \
                patch.object(Path,'iterdir',side_effect=AssertionError('unexpected scan')):
            result=metrics.resources(app)
        self.assertEqual(Path('public'),disk.call_args_list[0].args[0])
        self.assertEqual(dict(total=50,used=30,available=18),result['disk'])
        self.assertEqual(19*1024**3,result['video'][0]['minimum'])
        self.assertEqual(21*1024**3,result['disk_warning'])
        self.assertEqual(mem,result['memory'])
        self.assertNotIn('path', str(result))

    def test_unavailable_data_are_independent(self):
        with patch.object(metrics,'memory',side_effect=OSError), patch.object(metrics.config,'HTML_PUBLISH_MODE','local'), \
                patch.object(metrics.shutil,'disk_usage',return_value=NS(total=50,used=30,free=18)):
            result=metrics.resources(NS(bot_data={}))
        self.assertIsNone(result['memory'])
        self.assertEqual(18,result['disk']['available'])
        self.assertIsNone(result['video'])

    @unittest.skipUnless(shutil.which('node'), 'Node needed for polling tests')
    def test_visibility_polling(self):
        script=Path(__file__).with_name('test_admin_tools.js')
        result=subprocess.run(['node','--test',str(script)],capture_output=True,text=True,encoding='utf-8',timeout=20)
        self.assertEqual(0,result.returncode,result.stdout+result.stderr)
