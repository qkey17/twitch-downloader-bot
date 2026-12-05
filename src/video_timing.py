"""Aggregate wall-clock timings for a single video part."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import logging
from time import monotonic

_current = ContextVar('video_part_timing', default=None)
log = logging.getLogger(__name__)


class PartTiming:
    def __init__(self):
        self.stats = Counter()
        self.start = monotonic()

    @contextmanager
    def capture(self):
        token = _current.set(self.stats)
        try:
            yield
        finally:
            _current.reset(token)


@contextmanager
def profile_part(number, timing=None):
    timing = timing or PartTiming()
    stats = timing.stats
    outcome = 'done'
    try:
        with timing.capture():
            yield stats
    except BaseException:
        outcome = 'interrupted'
        raise
    finally:
        log.info('video_part_timing part=%s outcome=%s total_ms=%d %s',
                 number, outcome, round((monotonic() - timing.start) * 1000),
                 ' '.join(f'{key}={round(value)}' for key, value in sorted(stats.items())
                          if key != 'body_finished'))


@contextmanager
def measure(phase):
    stats = _current.get()
    if stats is None:
        yield
        return
    start = monotonic()
    try:
        yield
    finally:
        stats[phase + '_ms'] += (monotonic() - start) * 1000


def timed(phase):
    def decorate(function):
        @wraps(function)
        async def measured(*args, **kwargs):
            with measure(phase):
                return await function(*args, **kwargs)
        return measured
    return decorate


def count(name, amount=1):
    if (stats := _current.get()) is not None:
        stats[name] += amount


def mark_body_finished():
    if (stats := _current.get()) is not None:
        stats['body_finished'] = monotonic()


@contextmanager
def measure_send():
    stats = _current.get()
    start = monotonic()
    with measure('send_http'):
        try:
            yield
        finally:
            if stats is not None and (finished := stats.pop('body_finished', None)) is not None:
                stats['loopback_body_ms'] += (finished - start) * 1000
                stats['wait_local_api_ms'] += (monotonic() - finished) * 1000
