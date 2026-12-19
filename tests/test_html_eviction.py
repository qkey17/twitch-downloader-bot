"""Manual HTML eviction and interrupted-operation recovery on disposable storage."""
from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import config, html_cleanup
from src.database import database as db, db_core, db_results as results
from src.ready_html import HtmlUnavailable, ReadyHtml, available_results
from tools import daily_backup as daily, html_evict, html_protection, html_storage

import test_result_registry as fixture


class HtmlEvictionTests(unittest.TestCase):
    setUp = fixture.ResultRegistryTestCase.setUp
    publish = fixture.ResultRegistryTestCase.publish
    rows = fixture.ResultRegistryTestCase.rows

    def publish_current(self, text='old', vod='123456789', channel='42'):
        plan = results.Publication(vod, mode='public', stable=True)
        self.addCleanup(plan.close)
        plan.reserve()
        plan.meta = {'title': 'VOD', 'channel': 'login', 'channel_id': channel}
        plan.stats = {'messages': 25}
        self.publish(plan, text * 16000)
        cache = plan.complete()
        plan.close()
        return plan, cache

    def config(self, plan):
        backup, offsite = self.root/'backup', self.root/'offsite'
        backup.mkdir(exist_ok=True)
        offsite.mkdir(exist_ok=True)
        return SimpleNamespace(html_roots=[plan.root], database=Path(db_core.DB_PATH),
                               backup_dir=backup, offsite_state=offsite)

    def candidate(self, plan):
        row, = [row for row in html_storage.registry(Path(db_core.DB_PATH)) if row['id'] == plan.id]
        if os.name == 'nt':
            with patch.object(html_storage, 'allocated', return_value=49152):
                return html_storage.plan_entry(row, plan.path(), plan.path().stat(), daily.snapshots)
        return html_storage.plan_entry(row, plan.path(), plan.path().stat(), daily.snapshots)

    def evict(self, plan, protected=None, before_validate=None):
        approved = self.candidate(plan)

        def validate(con, entry, pending):
            if before_validate:
                before_validate(pending)
            html_storage.validate_entry(con, entry, protected or set(), daily.snapshots, pending=pending)

        page = html_evict.placeholder(plan.vod_id, 'example_bot')
        if os.name == 'nt':
            with patch.object(html_storage, 'allocated', return_value=49152):
                return html_cleanup.evict_result(approved, page, validate)
        return html_cleanup.evict_result(approved, page, validate)

    def phase(self):
        with closing(db_core._connect()) as con:
            return con.execute('SELECT phase FROM html_deletions').fetchone()[0]

    def test_eviction_preserves_history_url_and_republishes_for_old_cards(self):
        plan, cache = self.publish_current()
        db.add_user_history(7, cache)
        self.evict(plan)
        self.assertEqual('done', self.phase())
        page = plan.path().read_text(encoding='utf-8')
        self.assertIn('https://t.me/example_bot', page)
        self.assertIn('https://www.twitch.tv/videos/123456789', page)
        self.assertEqual(plan.ref, db.get_history_for_user(7)[0]['html_url'])
        self.assertEqual(25, db.get_history_for_user(7)[0]['messages'])
        self.assertIsNone(results.get_ready_result(plan.vod_id))
        self.assertEqual({}, available_results([plan.vod_id]))
        with self.assertRaises(HtmlUnavailable):
            ReadyHtml(plan.vod_id, plan.id).open(threading.Event())

        rebuilt, same_cache = self.publish_current('new')
        self.assertEqual((plan.ref, plan.id, cache), (rebuilt.ref, rebuilt.result_id, same_cache))
        self.assertEqual(plan.id, results.get_ready_result(plan.vod_id)['id'])
        self.assertIn('newnew', plan.path().read_text(encoding='utf-8'))
        ready = ReadyHtml(plan.vod_id, plan.id)
        try:
            ready.open(threading.Event())
            self.assertTrue(ready.handle.read().startswith(b'<html>new'))
        finally:
            ready.close()

    def test_protection_added_at_final_check_causes_cancel_on_recovery(self):
        plan, _ = self.publish_current()
        before = plan.path().read_bytes()
        protected = {'99'}
        with self.assertRaisesRegex(ValueError, 'eligibility'):
            self.evict(plan, protected, lambda pending: protected.add('42') if pending else None)
        self.assertEqual('pending', self.phase())
        self.assertEqual(before, plan.path().read_bytes())
        html_cleanup.run_cleanup()
        self.assertEqual('cancelled', self.phase())
        self.assertEqual(before, plan.path().read_bytes())
        self.assertEqual([plan.path()], list(plan.root.iterdir()))

    def test_interruption_after_replace_finalizes_on_restart_without_replacement(self):
        plan, _ = self.publish_current()
        with patch.object(html_cleanup, '_recover_eviction', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.evict(plan)
        self.assertEqual('pending', self.phase())
        before = plan.path().stat().st_ino
        self.assertIsNone(results.get_ready_result(plan.vod_id))
        html_cleanup.run_cleanup()
        html_cleanup.run_cleanup()
        self.assertEqual('done', self.phase())
        self.assertEqual(before, plan.path().stat().st_ino)
        self.assertTrue(results.evicted_result(self.rows()[0]))

    def test_verified_snapshot_accepts_evicted_result_and_rejects_pending_journal(self):
        plan, _ = self.publish_current()
        cfg = self.config(plan)
        with patch.object(daily.snapshots, '_require_stopped'):
            baseline = cfg.backup_dir / 'baseline'
            daily.snapshots.create_backup(cfg.database, cfg.html_roots, baseline,
                                          maintenance_stopped=True, reserve_bytes=0)
            cfg.reserve_bytes = 0
            html_evict.verify_snapshot(cfg, baseline, [self.candidate(plan)], lambda: None)
            protected = {'99'}
            with self.assertRaises(ValueError):
                self.evict(plan, protected, lambda pending: protected.add('42') if pending else None)
            with self.assertRaisesRegex(daily.snapshots.BackupError, 'interrupted manual HTML eviction'):
                daily.snapshots.create_backup(cfg.database, cfg.html_roots, cfg.backup_dir/'interrupted',
                                              maintenance_stopped=True, reserve_bytes=0)
            html_cleanup.run_cleanup()
            self.evict(plan)
            after = cfg.backup_dir/'after'
            daily.snapshots.create_backup(cfg.database, cfg.html_roots, after,
                                          maintenance_stopped=True, reserve_bytes=0)
            daily.snapshots.verify_backup(after)

    def test_concurrent_publication_and_result_lease_are_excluded(self):
        plan, _ = self.publish_current()
        with results._recovery_lease(plan.id):
            with self.assertRaisesRegex(html_cleanup.UnsafeDeletion, 'in use'):
                self.evict(plan)
        updating = results.Publication(plan.vod_id, mode='public', stable=True)
        updating.reserve()
        try:
            with self.assertRaisesRegex(html_cleanup.UnsafeDeletion, 'publication is active'):
                self.evict(plan)
        finally:
            updating.close()
        self.assertIsNotNone(results.get_ready_result(plan.vod_id))

    @unittest.skipUnless(os.name == 'posix', 'Linux administrative apply and filesystem identity')
    def test_explicit_apply_uses_reviewed_plan_and_local_snapshot(self):
        plan, _ = self.publish_current()
        roots = self.config(plan)
        for directory in (roots.backup_dir, roots.offsite_state):
            directory.chmod(0o700)
        for name in ('admin', 'state', 'deployment'):
            (self.root/name).mkdir(mode=0o700)
        config_path = self.root/'admin/daily-backup.json'
        values = dict(database=str(roots.database), html_roots=[str(plan.root)],
                      backup_dir=str(roots.backup_dir), offsite_state=str(roots.offsite_state),
                      admin_dir=str(config_path.parent), state_dir=str(self.root/'state'),
                      deploy_lock=str(self.root/'deployment/deploy.lock'), socket=str(self.root/'control.sock'))
        config_path.write_text(json.dumps(values), encoding='utf8')
        config_path.chmod(0o600)
        cfg = daily.Config(values)
        daily.Store(cfg.state_dir).write('hold', True)
        for path in (cfg.deploy_lock, cfg.state_dir/'offsite.lock', cfg.offsite_state/'offsite.lock'):
            path.touch(mode=0o600)
        report = html_storage.report(cfg, set(), daily.snapshots, daily.offsite)
        approved = self.root/'plan.json'
        approved.write_text(json.dumps([report['candidates'][0]['eviction']]), encoding='utf8')
        approved.chmod(0o600)
        digest = hashlib.sha256(approved.read_bytes()).hexdigest()
        snapshot = cfg.backup_dir/'baseline'
        gate = SimpleNamespace(slot=True, run=lambda phase, work, **kwargs: work())
        adapter = SimpleNamespace(operational_gate=lambda tool: gate, cancellation=lambda: nullcontext(lambda: None))
        verifier = daily.snapshots.verify_backup

        def verify(directory, **kwargs):
            kwargs['reserve_bytes'] = 0
            return verifier(directory, **kwargs)

        with patch.object(config, 'HTML_PUBLISH_MODE', 'public'), patch.object(daily.snapshots, '_require_stopped'), \
                patch.object(daily.snapshots, 'slot_adapter', return_value=adapter), \
                patch.object(daily.snapshots, 'verify_backup', side_effect=verify), \
                patch.object(daily.Controller, '_space'), patch.object(daily.Runtime, 'command', return_value=b'inactive'):
            daily.snapshots.create_backup(cfg.database, cfg.html_roots, snapshot, maintenance_stopped=True,
                                          reserve_bytes=0)
            with self.assertRaisesRegex(ValueError, 'checksum'):
                html_evict.apply(config_path, approved, '0'*64, snapshot, 'example_bot')
            alternate_policy = config_path.with_name(self.policy.name)
            alternate_policy.write_text('[]', encoding='utf8')
            alternate_policy.chmod(0o600)
            html_protection.change(self.policy, '42', True, html_protection.read(self.policy)[1])
            with self.assertRaisesRegex(ValueError, 'Plan no longer matches'):
                html_evict.apply(config_path, approved, digest, snapshot, 'example_bot')
            self.assertIsNotNone(results.get_ready_result(plan.vod_id))
            html_protection.change(self.policy, '42', False, html_protection.read(self.policy)[1])
            result = html_evict.apply(config_path, approved, digest, snapshot, 'example_bot')
        self.assertEqual(1, result['applied'])
        self.assertEqual(report['candidates'][0]['net_allocated_bytes'], result['net_allocated_bytes'])
        self.assertTrue(results.evicted_result(self.rows()[0]))

    @unittest.skipUnless(os.name == 'posix', 'Linux blocks and open inode semantics')
    def test_dry_run_net_accounting_with_open_reader_and_hardlink_exclusion(self):
        plan, _ = self.publish_current()
        cfg = self.config(plan)
        hardlink = plan.root/'hardlink.html'
        os.link(plan.path(), hardlink)
        report = html_storage.report(cfg, set(), daily.snapshots, daily.offsite)
        self.assertEqual(['shared_inode', 'unregistered_file'], sorted(row['reason'] for row in report['exclusions']))
        hardlink.unlink()
        with plan.path().open('rb') as reader:
            report = html_storage.report(cfg, set(), daily.snapshots, daily.offsite)
            candidate, = report['candidates']
            outcome = self.evict(plan)
            self.assertEqual(candidate['net_allocated_bytes'], outcome['net_allocated_bytes'])
            self.assertEqual(0, os.fstat(reader.fileno()).st_nlink)
            self.assertTrue(reader.read().startswith(b'<html>old'))
        report = html_storage.report(cfg, set(), daily.snapshots, daily.offsite)
        self.assertEqual([], report['candidates'])
        self.assertEqual(0, report['html']['files'])
        self.assertEqual(1, report['evicted_placeholders']['files'])
