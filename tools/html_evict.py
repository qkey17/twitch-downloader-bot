"""Apply a private, reviewed HTML storage plan in an existing maintenance window."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from src import config, html_cleanup, html_publisher
from src.database import db_core
from tools import daily_backup as daily, html_protection, html_storage

snapshots = daily.snapshots
offsite = daily.offsite


def placeholder(vod_id, username):
    if (not re.fullmatch(r'[1-9][0-9]{0,19}', vod_id)
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', username)):
        raise ValueError('Invalid VOD or bot identity')
    return (
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex"><title>Чат VOD недоступен</title>'
        '<h1>Чат VOD недоступен</h1><p>Для повторной обработки '
        f'<a href="https://t.me/{username}">откройте бота</a> и отправьте ему '
        f'<a href="https://www.twitch.tv/videos/{vod_id}">ссылку на VOD</a>.</p></html>'
    ).encode('utf-8')


def load_plan(path, digest):
    offsite._private_file(path)
    raw = snapshots._read_small(path, 128 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Plan checksum differs from the approved checksum')
    entries = json.loads(raw, object_pairs_hook=snapshots._unique_object)
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64 or any(not isinstance(e, dict) for e in entries):
        raise ValueError('Expected a plan with 1 to 64 entries')
    keys = [entry.get('result_id') for entry in entries]
    if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
        raise ValueError('Plan contains invalid or repeated results')
    return entries


def verify_snapshot(config, snapshot, entries, check):
    if snapshot.parent != config.backup_dir:
        raise ValueError('Safety snapshot must belong to the configured backup directory')
    offsite._private(snapshot)
    manifest = snapshots.verify_backup(snapshot, reserve_bytes=config.reserve_bytes, cancel=check)
    if manifest['source_database'] != str(config.database):
        raise ValueError('Safety snapshot belongs to a different database')
    files = {member['path']: member for member in manifest['files']}
    for entry in entries:
        path = Path(entry['path'])
        root = manifest['roots'].index(str(path.parent))
        member = files.get(f'html/{root}/{path.name}')
        if not member or member['sha256'] != entry['sha256'] or member['identity'] != entry['identity']:
            raise ValueError('Safety snapshot does not cover the reviewed HTML')


def apply(config_path, plan, digest, snapshot, username):
    offsite._private_file(config_path)
    config_bytes = snapshots._read_small(config_path, 65536)
    cfg = daily.Config(json.loads(config_bytes, object_pairs_hook=snapshots._unique_object))
    if (Path(db_core.DB_PATH).resolve() != cfg.database or config.HTML_PUBLISH_MODE != 'public'
            or not html_publisher.PUBLIC_HTML_DIR):
        raise ValueError('Application storage settings differ from the backup configuration')
    public_root = Path(html_publisher.PUBLIC_HTML_DIR).resolve()
    if public_root not in cfg.html_roots:
        raise ValueError('Public HTML root is missing from the backup configuration')
    entries = load_plan(plan, digest)
    pages = [placeholder(entry['vod_id'], username) for entry in entries]
    if any(Path(entry['path']).parent != public_root for entry in entries):
        raise ValueError('Only the configured public HTML root is supported')

    for directory in (cfg.state_dir, cfg.offsite_state):
        offsite._private(directory)
        offsite._private_file(directory / 'offsite.lock')
    controller = daily.Controller(cfg, daily.Runtime(cfg, config_path))
    adapter = snapshots.slot_adapter()
    # Use the trusted installed adapter rather than any source-checkout fallback.
    gate = adapter.operational_gate(cfg.admin_dir / 'backup_restore.py')
    if not gate.slot:
        raise ValueError('A configured resource slot is required')
    protection = config_path.with_name('html-protected-channels.json')

    if cfg.admin_dir == html_protection.path().parent and protection != html_protection.path():
        raise ValueError('Eviction must use the production channel policy')

    def channels():
        return html_storage.protected_channels(protection, snapshots, offsite)

    def maintenance():
        if (not controller._held() or controller._owner()
                or any(controller.store.read(name) is not None for name in ('pending', 'candidate'))
                or os.path.lexists(cfg.socket.with_name(cfg.socket.name+'.committed'))
                or any(path != cfg.deploy_lock for path in cfg.deploy_lock.parent.iterdir())
                or snapshots._read_small(config_path, 65536) != config_bytes):
            raise ValueError('Administrative maintenance state is not safe')
        timer = controller.runtime.command(['/usr/bin/systemctl', 'show', 'tdb-daily-backup.timer',
                                            '--property=ActiveState', '--value']).strip()
        if timer != b'inactive':
            raise ValueError('Daily backup timer is still active')
        for service in (cfg.service, 'tdb-daily-backup.service', 'tdb-backup-recover.service'):
            snapshots._require_stopped(service)
        controller._space()

    with controller.locked(), daily.file_lock(cfg.offsite_state / 'offsite.lock'), adapter.cancellation() as check:
        maintenance()

        def precheck():
            report = html_storage.report(cfg, channels(), snapshots, offsite)
            current = {item['eviction']['result_id']: item['eviction'] for item in report['candidates']}
            if any(current.get(entry['result_id']) != entry for entry in entries):
                raise ValueError('Plan no longer matches the dry-run report')
            verify_snapshot(cfg, snapshot, entries, check)

        gate.run('html-eviction-precheck', precheck, wait=120, check=check)

        def validate(con, entry, pending):
            check()
            maintenance()
            html_storage.validate_entry(con, entry, channels(), snapshots, pending=pending)

        free_before = html_cleanup._free(public_root)
        applied = []
        def evict(entry, page):
            with html_protection.locked(protection):
                return html_cleanup.evict_result(entry, page, validate)

        for entry, page in zip(entries, pages):
            result = gate.run('html-eviction', lambda: evict(entry, page), wait=120, check=check)
            applied.append(result)
            print(json.dumps(dict(status='evicted', **result)), flush=True)
        free_after = html_cleanup._free(public_root)
        return dict(status='ok', applied=len(applied), free_before=free_before, free_after=free_after,
                    net_allocated_bytes=sum(row['net_allocated_bytes'] for row in applied))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--snapshot', required=True, type=Path)
    parser.add_argument('--bot-username', required=True)
    args = parser.parse_args()
    if sys.platform != 'linux' or os.geteuid() == 0:
        parser.error('Linux service account required')
    try:
        print(json.dumps(apply(snapshots._absolute(args.config), snapshots._absolute(args.plan), args.sha256,
                               snapshots._absolute(args.snapshot), args.bot_username)))
    except Exception as error:
        parser.exit(1, json.dumps(dict(status='stopped', category=type(error).__name__))+'\n')


if __name__ == '__main__':
    main()
