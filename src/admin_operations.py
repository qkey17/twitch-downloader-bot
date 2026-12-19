"""Owner Mini App data. No filesystem scans in the resource view."""
from dataclasses import dataclass
import asyncio
from pathlib import Path
import shutil

from src import config, video_fragments as video
from tools import html_storage


@dataclass
class ChannelPreview:
    token: str
    channel: str
    enabled: bool
    revision: str
    task: asyncio.Task | None = None


def memory(path=Path('/proc/meminfo')):
    values = {}
    for line in path.read_text(encoding='ascii').splitlines():
        name, _, data = line.partition(':')
        if name in ('MemTotal', 'MemAvailable', 'MemFree'):
            count, unit = data.split()
            if unit != 'kB':
                raise ValueError('Invalid memory metrics')
            values[name] = int(count) * 1024
    total, available, free = (values[k] for k in ('MemTotal','MemAvailable','MemFree'))
    if not 0 <= free <= total or not 0 <= available <= total or total == 0:
        raise ValueError('Invalid memory metrics')
    return dict(total=total, used=total-available, available=available, free=free)


def resources(app):
    disk_data = None
    try:
        root = Path(config.PUBLIC_HTML_DIR if config.HTML_PUBLISH_MODE == 'public' else config.OUT_DIR)
        usage = shutil.disk_usage(root)
        disk_data = dict(total=usage.total, used=usage.used, available=usage.free)
    except (OSError, TypeError, ValueError):
        pass
    try:
        ram = memory()
    except (OSError, KeyError, ValueError):
        ram = None
    manager = video.service(app)
    video_thresholds = None
    if manager is not None:
        try:
            volume = video._disk_paths(manager.root)
            video_thresholds = [dict(kind=kind, minimum=video.RESERVE + work,
                                     available=shutil.disk_usage(path).free)
                                for kind, path, work in zip(
                                    ('shared',) if len(volume)==1 else ('spool','api'), volume, video._disk_work(volume))]
        except (OSError, ValueError):
            pass
    return dict(disk=disk_data, memory=ram, disk_warning=html_storage.FREE_WARNING,
                disk_target=html_storage.FREE_TARGET, video=video_thresholds,
                video_memory=video.VIDEO_MEMORY_MIB)
