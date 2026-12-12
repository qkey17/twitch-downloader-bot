"""Run one owned blocking operation; never detach its writes on cancellation."""
import asyncio
from contextvars import copy_context


async def finish(awaitable):
    """Drain an owned cleanup even when the caller is cancelled repeatedly."""
    owned = asyncio.ensure_future(awaitable)
    cancelled = False
    while not owned.done():
        try:
            await asyncio.shield(owned)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if cancelled:
        if not owned.cancelled():
            owned.exception()
        raise asyncio.CancelledError
    return owned.result()


async def run_blocking(function, *args, on_cancel=None, **kwargs):
    def invoke():
        # Return failures as values while draining: Python 3.14 shield otherwise
        # logs them as unhandled after cancellation, even when we retrieve them.
        try:
            return True, function(*args, **kwargs)
        except BaseException as exc:
            return False, exc

    # Do not create an independently cancellable Task for an executor job.
    # Only this owner sees the Future, and it always awaits it under shield.
    context = copy_context()
    work = asyncio.get_running_loop().run_in_executor(None, context.run, invoke)
    try:
        succeeded, result = await asyncio.shield(work)
    except asyncio.CancelledError:
        try:
            if on_cancel is not None:
                on_cancel()
        finally:
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    continue
            if not work.cancelled():
                work.exception()
        raise
    if not succeeded:
        raise result
    return result
