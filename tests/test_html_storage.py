"""Read-only HTML storage monitoring against synthetic production-shaped data."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from src.database import db_results
from tools import daily_backup as daily, html_storage as storage


class HtmlStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.html = self.root / 'html'
        self.backup = self.root / 'backup'
        self.offsite = self.root / 'offsite'
        self.spool = self.root / 'spool'
        for directory in (self.html, self.backup, self.offsite, self.spool):
            directory.mkdir()
        self.database = self.root / 'history.db'
        with closing(sqlite3.connect(self.database)) as con:
            db_results.create_schema(con)
        self.config = SimpleNamespace(database=self.database, html_roots=[self.html],
                                      backup_dir=self.backup, offsite_state=self.offsite)

    def row(self, number, vod, channel, *, state='ready', managed=1, previous=None, current=None,
            completed=100, stable=True):
        key = f'{number:032x}'
        name = f'chat_{key}.html'
        path = self.html / name
        content = b'<html>ready</html>'
        if managed and state == 'ready':
            path.write_bytes(content)
        if current is None:
            current = managed == 1 and state == 'ready'
        if os.name == 'posix':
            keys = [key]
            if stable:
                keys.append(uuid.uuid5(uuid.NAMESPACE_URL, f'tcd:html-online:{vod}').hex)
            for lease in keys:
                (self.spool / f'tdb-result-{lease}.lock').write_bytes(f'TDB_RESULT_V1 {lease}\n'.encode())
        metadata = {'channel': 'same-or-renamed-login', 'channel_id': channel, '_stable_html': stable}
        with closing(sqlite3.connect(self.database)) as con, con:
            con.execute("""INSERT INTO html_results
                (id,vod_id,fmt,origin,state,root,filename,html_ref,lease_root,managed,size_bytes,
                 sha256,created_at,completed_at,previous_id,meta_json)
                VALUES (?,?,'html_online','generated',?,?,?,?,?,?,?,?,100,?,?,?)""",
                (key, vod, state, str(self.html), name, f'https://example.test/html/{name}',
                 str(self.spool), managed, len(content), hashlib.sha256(content).hexdigest(),
                 completed, previous, json.dumps(metadata)))
            if current:
                con.execute("INSERT INTO html_current VALUES (?,'html_online',?)", (vod, key))
        return path

    def report(self, channels=(), free=21 * storage.GIB, blocks=8192):
        with patch.object(storage, 'allocated', return_value=blocks), \
                patch.object(storage, 'placeholder_allocation', return_value=4096), \
                patch.object(storage.shutil, 'disk_usage', return_value=SimpleNamespace(free=free)):
            return storage.report(self.config, set(channels), daily.snapshots, daily.offsite)

    def test_candidates_exclude_protected_ambiguous_active_and_unverified(self):
        new = self.row(1, '101', '12', current=True, stable=True, completed=200)
        old = self.row(2, '102', '12', completed=10)
        protected = self.row(3, '103', '42')
        conflict = self.row(4, '104', '12')
        self.row(5, '104', '42', managed=0)
        unknown = self.row(6, '105', None)
        publishing = self.row(7, '106', '12')
        self.row(8, '106', '12', state='publishing', previous=f'{7:032x}')
        changed = self.row(9, '107', '12')
        changed.write_bytes(changed.read_bytes().replace(b'ready', b'other'))
        unmanaged = self.html / 'unregistered.html'
        unmanaged.write_bytes(b'actual HTML')
        before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}

        result = self.report(['42'], free=22 * storage.GIB - 4096)

        self.assertEqual([item['path'] for item in result['candidates']], [str(old), str(new)])
        self.assertEqual([item['in_target_plan'] for item in result['candidates']], [True, False])
        self.assertTrue(result['candidates'][1]['current_result'])
        self.assertEqual({Path(item['path']): item['reason'] for item in result['exclusions']},
                         {protected: 'protected_broadcaster', conflict: 'ambiguous_broadcaster',
                          unknown: 'ambiguous_broadcaster', publishing: 'operation_in_progress',
                          changed: 'unverified_file', unmanaged: 'unregistered_file'})
        self.assertEqual(result['html']['files'], 8)
        self.assertEqual(result['registered_ready_html']['files'], 7)
        self.assertEqual(result['protected_html']['allocated_bytes'], 16384)
        self.assertEqual(result['filesystems'][0]['possible_reclaim_bytes'], 8192)
        self.assertEqual(result['filesystems'][0]['shortfall_after_candidates_bytes'], 0)
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()})

    def test_warning_boundaries_backup_totals_and_shortfall(self):
        self.row(1, '101', '12')
        complete = self.backup / 'complete'
        complete.mkdir()
        payload = b'snapshot'
        (complete / 'database.sqlite3').write_bytes(payload)
        manifest = json.dumps(dict(format=daily.snapshots.FORMAT, source_database=str(self.database),
                                   roots=[str(self.html)], directories=[dict(path='html', identity=None)],
                                   files=[dict(path='database.sqlite3', identity=None, size=len(payload),
                                               sha256=hashlib.sha256(payload).hexdigest())])).encode()
        (complete / 'manifest.json').write_bytes(manifest)
        (complete / 'COMPLETE').write_bytes(hashlib.sha256(manifest).hexdigest().encode() + b'\n')
        broken = self.backup / 'broken'
        broken.mkdir()
        (broken / 'COMPLETE').write_bytes(b'broken')
        (self.offsite / f"tdb-v1-20261218T000000Z-{'1' * 32}.tar.gz.age").write_bytes(b'archive')
        (self.offsite / 'job.json').write_bytes(b'{}')

        result = self.report(['12'], free=21 * storage.GIB, blocks=storage.GIB)
        self.assertTrue(result['html']['warning'])
        self.assertTrue(result['protected_html']['warning'])
        self.assertFalse(result['filesystems'][0]['warning'])
        self.assertEqual(result['filesystems'][0]['shortfall_after_candidates_bytes'], storage.GIB)
        self.assertEqual(result['backups']['snapshot_storage']['files'], 4)
        self.assertEqual(result['backups']['complete_snapshots'], 1)
        self.assertEqual(result['backups']['complete_snapshot_files']['logical_bytes'],
                         len(payload) + len(manifest) + 65)
        self.assertEqual(result['backups']['offsite_ciphertext']['files'], 1)
        self.assertTrue(self.report(free=21 * storage.GIB - 1)['filesystems'][0]['warning'])
        self.assertFalse(self.report(blocks=storage.GIB - 1)['html']['warning'])

    @unittest.skipUnless(os.name == 'posix', 'Linux flock')
    def test_active_stable_result_lease_and_release(self):
        self.row(1, '101', '12', current=True, stable=True)
        key = uuid.uuid5(uuid.NAMESPACE_URL, 'tcd:html-online:101').hex
        lease_path = self.spool / f'tdb-result-{key}.lock'
        with lease_path.open('r+b') as lease:
            self.assertTrue(db_results.try_lock_file(lease))
            result = self.report()
            self.assertEqual(result['candidates'], [])
            self.assertEqual(result['exclusions'][0]['reason'], 'active_lease')
        self.assertEqual(len(self.report()['candidates']), 1)

    @unittest.skipUnless(os.name == 'posix', 'Linux inode accounting')
    def test_shared_inode_and_pending_deletion_are_excluded(self):
        shared = self.row(1, '101', '12')
        os.link(shared, self.html / 'duplicate.html')
        pending = self.row(2, '102', '12')
        with closing(sqlite3.connect(self.database)) as con, con:
            con.execute("""INSERT INTO html_deletions
                (result_id,phase,root,filename,quarantine,device,inode,size_bytes,mtime_ns,created_at,updated_at)
                VALUES (?,'pending',?,?,'quarantine','1','2',1,'3',5,6)""",
                (f'{2:032x}', str(self.html), pending.name))
        result = self.report()
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['html']['files'], 2)
        self.assertEqual({Path(item['path']).name: item['reason'] for item in result['exclusions']},
                         {shared.name: 'shared_inode', pending.name: 'operation_in_progress',
                          'duplicate.html': 'unregistered_file'})

    def test_isolated_admin_cli_loads_protection_and_rejects_names(self):
        self.row(1, '101', '12')
        config = self.root / 'daily-backup.json'
        config.write_text(json.dumps(dict(database=str(self.database), html_roots=[str(self.html)],
                                          backup_dir=str(self.backup), offsite_state=str(self.offsite),
                                          admin_dir=str(self.root / 'admin'), state_dir=str(self.root / 'state'),
                                          socket=str(self.root / 'control.sock'),
                                          deploy_lock=str(self.root / 'deploy.lock'))))
        alternate = config.with_name('html-protected-channels.json')
        alternate.write_text('["99"]')
        alternate.chmod(0o600)
        admin = self.root / 'tdb-admin'
        admin.mkdir(mode=0o700)
        protected = admin / 'html-protected-channels.json'
        protected.write_text('[12, "12"]')
        config.chmod(0o600)
        protected.chmod(0o600)
        fixture = f'''
import os
import runpy
import sys
from types import SimpleNamespace
if os.name == 'posix':
    import pwd
    pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.root)!r})
    os.environ['HOME'] = {str(self.root / 'different-home')!r}
else:
    os.environ['USERPROFILE'] = {str(self.root)!r}
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        cmd = [sys.executable, '-I', '-S', '-B', '-c', fixture, str(Path(daily.__file__)),
               '--config', str(config), 'html-storage']
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['protected_channels'], ['12'])
        self.assertEqual(report['protected_html']['files'], 1)
        protected.write_text('["same-or-renamed-login"]')
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stderr)['code'], 'invalid_html_protection')
