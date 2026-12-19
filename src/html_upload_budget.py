"""Durable budget for Local Bot API HTML requests and unconfirmed copies."""
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import stat

from src.video_range_state import State, open_checkpoint


log = logging.getLogger(__name__)
_CHECKPOINT_LIMIT = 1024


class HtmlUploadBudget:
    def __init__(self, spool, api_invocation):
        root = Path(spool) / '.html-upload-budget'
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or root.is_symlink()
                or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise OSError('unsafe HTML upload budget directory')
        self.store = State(root)
        self.path = root / 'state.json'
        self.api_invocation = api_invocation
        self.active = self.pending = 0
        self.invocation = None
        self.revision = 0
        self.probe = None
        with open_checkpoint(self.path, _CHECKPOINT_LIMIT) as file:
            if file is None:
                return
            try:
                raw = file.read(_CHECKPOINT_LIMIT + 1)
                saved = json.loads(raw) if len(raw) <= _CHECKPOINT_LIMIT else None
            except (ValueError, RecursionError) as exc:
                raise OSError('invalid HTML upload budget') from exc
            if (not isinstance(saved, dict) or set(saved) != {'version', 'active', 'pending', 'invocation'}
                    or type(saved['version']) is not int or saved['version'] != 1
                    or any(type(saved[k]) is not int or not 0 <= saved[k] < 2**63 for k in ('active', 'pending'))
                    or (saved['invocation'] is not None
                        and (not isinstance(saved['invocation'], str)
                             or not re.fullmatch(r'[0-9a-f]{32}', saved['invocation'])))):
                raise OSError('invalid HTML upload budget')
            # A saved active claim may already have reached the server. Its
            # invocation must be observed after restart, like a video fence.
            self.pending = saved['pending'] + saved['active']
            self.invocation = None if saved['active'] else saved['invocation']

    def _save(self, active, pending, invocation):
        state = dict(version=1, active=active, pending=pending, invocation=invocation)
        self.store.save(state if active or pending else None, path=self.path)

    def claim(self, amount):
        active = self.active + amount
        self._save(active, self.pending, self.invocation)
        self.active = active

    def finish(self, amount, uncertain):
        self.active -= amount
        if uncertain:
            self.pending += amount
            self.invocation = None
            self.revision += 1
        try:
            self._save(self.active, self.pending, self.invocation)
        except OSError:
            # The pre-request checkpoint still accounts for the claim after
            # restart, even if the update could not be made durable.
            log.warning('html_upload_budget_checkpoint_unavailable')
        if uncertain:
            self.probe_pending()

    def probe_pending(self):
        if self.pending and (self.probe is None or self.probe.done()):
            self.probe = asyncio.create_task(self._observe(), name='tdb-html-upload-budget')
        return self.probe

    async def _observe(self):
        revision = self.revision
        invocation = await asyncio.to_thread(self.api_invocation)
        if not invocation or revision != self.revision or invocation == self.invocation:
            return
        # First observe the live invocation after the HTTP client unwinds.
        # Only a subsequent different invocation proves the old work ended.
        pending = self.pending if self.invocation is None else 0
        observed = invocation if pending else None
        try:
            self._save(self.active, pending, observed)
        except OSError:
            log.warning('html_upload_budget_checkpoint_unavailable')
            return
        self.pending, self.invocation = pending, observed
        self.revision += 1
