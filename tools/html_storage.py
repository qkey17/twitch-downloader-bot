
"""Read-only HTML storage report and reviewable eviction candidates."""
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import uuid
from urllib.parse import unquote, urlsplit

GIB = 1024**3
HTML_WARNING = GIB
FREE_WARNING = 21 * GIB
FREE_TARGET = 22 * GIB


def broadcaster(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) else None


def protected_channels(path, snapshots, offsite):
    if not os.path.lexists(path):
        return set()
    offsite._private_file(path)
    values = json.loads(snapshots._read_small(path, 65536))
    if not isinstance(values, list) or any(broadcaster(value) is None for value in values):
        raise ValueError('invalid protected broadcaster IDs')
    return {broadcaster(value) for value in values}


def files(root, snapshots, device):
    for name, info in snapshots._entries(root):
        path = root / name
        if info.st_dev != device:
            continue
        if stat.S_ISDIR(info.st_mode):
            yield from files(path, snapshots, device)
        else:
            yield path, info


def allocated(info):
    blocks = getattr(info, 'st_blocks', None)
    return blocks * 512 if blocks is not None else None


def totals(entries):
    sizes = {(info.st_dev, info.st_ino): info for _, info in entries}
    blocks = [allocated(info) for info in sizes.values()]
    return dict(files=len(sizes), logical_bytes=sum(info.st_size for info in sizes.values()),
                allocated_bytes=sum(blocks) if all(n is not None for n in blocks) else None)


def html_usage(entries):
    usage = totals(entries)
    warning_bytes = usage['allocated_bytes']
    if warning_bytes is None:
        warning_bytes = usage['logical_bytes']
    return dict(usage, warning=warning_bytes >= HTML_WARNING)


def registry(database):
    con = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA query_only=ON')
        return registry_rows(con)
    finally:
        con.close()


def registry_rows(con):
    return [dict(row) for row in con.execute("""
            SELECT r.id, r.vod_id, r.origin, r.managed, r.state, r.root, r.filename, r.meta_json,
                   r.html_ref, r.size_bytes, r.sha256, r.completed_at, r.lease_root,
                   EXISTS(SELECT 1 FROM html_deletions d
                                     WHERE d.result_id=r.id AND d.phase IN ('pending','quarantined')) AS deleting,
                       EXISTS(SELECT 1 FROM html_results p
                                     WHERE p.previous_id=r.id AND p.state IN ('building','publishing')) AS publishing,
                       EXISTS(SELECT 1 FROM html_current c WHERE c.result_id=r.id) AS current_result
            FROM html_results r WHERE r.fmt='html_online'
        """)]


def meta(row):
    try:
        value = json.loads(row['meta_json'])
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def lease_exclusion(row, snapshots):
    # The report never creates lease markers. Linux flock observes the same
    # exclusive lock used by the application for sending and publishing.
    if os.name != 'posix':
        return None
    import fcntl

    if not row['lease_root'] or not Path(row['lease_root']).is_absolute():
        return 'unverified_lease'
    keys = [row['id']]
    if meta(row).get('_stable_html') is True:
        keys.append(uuid.uuid5(uuid.NAMESPACE_URL, f"tcd:html-online:{row['vod_id']}").hex)
    for key in keys:
        path = Path(row['lease_root']) / f'tdb-result-{key}.lock'
        try:
            with snapshots._open_input(path) as fd:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                marker = f'TDB_RESULT_V1 {key}\n'.encode('ascii')
                if os.read(fd, len(marker) + 1) != marker:
                    return 'unverified_lease'
        except BlockingIOError:
            return 'active_lease'
        except (OSError, snapshots.BackupError):
            return 'unverified_lease'
    return None


def exclusion(row, path, info, ids, protected, snapshots, budget):
    channel = broadcaster(meta(row).get('channel_id'))
    if channel is None or len(ids) != 1:
        return 'ambiguous_broadcaster'
    if channel in protected:
        return 'protected_broadcaster'
    if meta(row).get('_evicted_html') is True:
        return 'already_evicted'
    if row['deleting'] or row['publishing']:
        return 'operation_in_progress'
    if not row['current_result'] or row['origin'] != 'generated' or meta(row).get('_stable_html') is not True:
        return 'not_stable_current'
    ref = row['html_ref'] or ''
    if not ref.startswith('https://'):
        return 'not_public_https'
    try:
        ref_name = ref[6:] if ref.startswith('local:') else unquote(urlsplit(ref).path.rsplit('/', 1)[-1])
    except ValueError:
        return 'unverified_file'
    if info.st_nlink != 1:
        return 'shared_inode'
    if (info.st_size <= 0 or info.st_size != row['size_bytes']
            or not isinstance(row['id'], str) or not re.fullmatch(r'[0-9a-f]{32}', row['id'])
            or path.name != f"chat_{row['id']}.html" or ref_name != path.name
            or not re.fullmatch(r'[0-9a-f]{64}', row['sha256'] or '')):
        return 'unverified_file'
    if type(row['completed_at']) not in (int, float) or not math.isfinite(row['completed_at']):
        return 'unknown_completion_time'
    if allocated(info) is None:
        return 'unknown_allocation'
    if allocated(info) <= placeholder_allocation(path):
        return 'no_reclaim'
    lease = lease_exclusion(row, snapshots)
    if lease:
        return lease
    budget.check()
    try:
        identity = snapshots._digest(path, expected=snapshots._stamp(info), budget=budget)
    except (OSError, snapshots.BackupError):
        budget.check()
        return 'unverified_file'
    if identity['sha256'] != row['sha256']:
        return 'unverified_file'
    return None


def placeholder_allocation(path):
    # The placeholder fits one filesystem block on the supported Linux volume.
    return os.statvfs(path.parent).f_frsize if hasattr(os, 'statvfs') else 4096


def plan_entry(row, path, info, snapshots):
    return dict(result_id=row['id'], vod_id=row['vod_id'], path=str(path), html_ref=row['html_ref'],
                sha256=row['sha256'], identity=snapshots._stamp(info), allocated_bytes=allocated(info),
                broadcaster_id=broadcaster(meta(row).get('channel_id')))


def validate_entry(con, entry, protected, snapshots, *, pending):
    rows = registry_rows(con)
    owners = [row for row in rows if row['id'] == entry['result_id']]
    if len(owners) != 1:
        raise ValueError('Result is missing')
    row = owners[0]
    channel = broadcaster(meta(row).get('channel_id'))
    bindings = {broadcaster(meta(other).get('channel_id')) for other in rows if other['vod_id'] == row['vod_id']}
    refs = {other['vod_id'] for other in rows if other['html_ref'] == row['html_ref']
            or (other['root'], other['filename']) == (row['root'], row['filename'])}
    path = Path(entry['path'])
    if (not row['current_result'] or row['origin'] != 'generated' or not row['managed'] or row['state'] != 'ready'
            or meta(row).get('_stable_html') is not True or meta(row).get('_evicted_html')
            or row['publishing'] or row['deleting'] != pending or channel is None or channel in protected
            or bindings - {None} != {channel} or refs != {row['vod_id']}
            or path != Path(row['root']) / row['filename'] or not row['html_ref'].startswith('https://')):
        raise ValueError('Candidate eligibility changed')
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or entry != plan_entry(row, path, info, snapshots)):
        raise ValueError('Candidate identity changed')


def filesystem(root, disks):
    device = root.stat().st_dev
    if device not in disks:
        free = shutil.disk_usage(root).free
        disks[device] = dict(root=str(root), free_bytes=free, possible_reclaim_bytes=0)
    return device


def report(config, protected, snapshots, offsite):
    rows_by_path, channels, references = defaultdict(list), defaultdict(set), defaultdict(set)
    snapshots._no_links(config.database)
    for row in registry(config.database):
        channel = broadcaster(meta(row).get('channel_id'))
        if channel:
            channels[row['vod_id']].add(channel)
        if row['html_ref']:
            references[row['html_ref']].add(row['vod_id'])
        if row['root'] and row['filename'] and Path(row['filename']).name == row['filename']:
            rows_by_path[Path(row['root']) / row['filename']].append(row)

    disks, exclusions, candidates, live, ready, protected_files, placeholders = {}, [], [], [], [], [], []
    seen_paths, candidate_inodes, html_devices = set(), set(), set()
    for root in config.html_roots:
        device = filesystem(root, disks)
        html_devices.add(device)
        budget = snapshots._Budget(root, 0, 120)
        for path, info in files(root, snapshots, device):
            if path.suffix != '.html' or path in seen_paths:
                continue
            seen_paths.add(path)
            if not stat.S_ISREG(info.st_mode):
                exclusions.append(dict(path=str(path), reason='unsafe_file'))
                continue
            records = rows_by_path.get(path, ())
            matched = [row for row in records if row['managed'] == 1 and row['state'] == 'ready']
            entry = dict(path=str(path), logical_bytes=info.st_size, allocated_bytes=allocated(info))
            if any(meta(row).get('_evicted_html') is True for row in matched):
                placeholders.append((path, info))
            else:
                live.append((path, info))
                if matched:
                    ready.append((path, info))
            if any(channels[row['vod_id']] & protected for row in records):
                protected_files.append((path, info))
            if len(matched) == 1 and len({row['vod_id'] for row in records}) == 1:
                row = matched[0]
                entry.update(vod_id=row['vod_id'], current_result=bool(row['current_result']),
                             broadcaster_id=broadcaster(meta(row).get('channel_id')))
                if len(references[row['html_ref']]) > 1:
                    reason = 'ambiguous_registry'
                else:
                    reason = exclusion(row, path, info, channels[row['vod_id']], protected, snapshots, budget)
            else:
                reason = 'ambiguous_registry' if records else 'unregistered_file'
            if reason:
                exclusions.append(dict(entry, reason=reason))
            else:
                inode = (device, info.st_ino)
                if inode in candidate_inodes:
                    exclusions.append(dict(entry, reason='duplicate_inode'))
                    continue
                candidate_inodes.add(inode)
                net = entry['allocated_bytes'] - placeholder_allocation(path)
                candidates.append(dict(entry, completed_at=row['completed_at'], filesystem=disks[device]['root'],
                                       net_allocated_bytes=net, eviction=plan_entry(row, path, info, snapshots)))
                disks[device]['possible_reclaim_bytes'] += net

    backup_device = filesystem(config.backup_dir, disks)
    backup = [(path, info) for path, info in files(config.backup_dir, snapshots, backup_device)
              if stat.S_ISREG(info.st_mode)]
    complete = set()
    for name, info in snapshots._entries(config.backup_dir):
        path = config.backup_dir / name
        if not stat.S_ISDIR(info.st_mode) or not os.path.lexists(path / 'COMPLETE'):
            continue
        try:
            snapshots._manifest(path)
        except (OSError, snapshots.BackupError):
            continue
        complete.add(path)
    completed = [(path, info) for path, info in backup if any(parent in complete for parent in path.parents)]
    offsite_device = filesystem(config.offsite_state, disks)
    offsite_files = [(path, info) for path, info in files(config.offsite_state, snapshots, offsite_device)
                     if stat.S_ISREG(info.st_mode)]
    ciphertext = [(path, info) for path, info in offsite_files if re.fullmatch(offsite.NAME, path.name)]
    candidates.sort(key=lambda entry: (entry['completed_at'], -entry['allocated_bytes'], entry['path']))
    for device, disk in disks.items():
        disk['html_storage'] = device in html_devices
        disk['warning'] = disk['free_bytes'] < FREE_WARNING
        disk['target_shortfall_bytes'] = max(0, FREE_TARGET - disk['free_bytes'])
        remaining = disk['target_shortfall_bytes']
        for entry in candidates:
            if entry['filesystem'] == disk['root']:
                entry['in_target_plan'] = remaining > 0 and entry['allocated_bytes'] > 0
                remaining = max(0, remaining - entry['net_allocated_bytes'])
        disk['shortfall_after_candidates_bytes'] = remaining
    html = html_usage(live)
    protected_html = html_usage(protected_files)
    return dict(status='ok', dry_run=True,
                thresholds=dict(html_warning_bytes=HTML_WARNING, free_warning_bytes=FREE_WARNING, free_target_bytes=FREE_TARGET),
                html=html, registered_ready_html=totals(ready), evicted_placeholders=totals(placeholders),
                eviction_plan=[entry['eviction'] for entry in candidates if entry['in_target_plan']],
                protected_channels=sorted(protected), protected_html=protected_html,
                backups=dict(snapshot_storage=totals(backup), complete_snapshots=len(complete),
                             complete_snapshot_files=totals(completed), offsite_storage=totals(offsite_files),
                             offsite_ciphertext=totals(ciphertext)),
                filesystems=list(disks.values()),
                candidates=candidates,
                exclusions=sorted(exclusions, key=lambda entry: entry['path']))
