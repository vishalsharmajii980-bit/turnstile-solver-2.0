"""Generic bounded async operations; no site/challenge logic or automatic replay."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, TypeVar

T = TypeVar('T')
log = logging.getLogger('lifecycle')
_pending: set[asyncio.Future] = set()


class BrowserOperationTimeout(TimeoutError):
    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f'Browser operation deadline exceeded: {stage}')


class BrowserUnavailable(RuntimeError):
    def __init__(self, stage: str, restart_required: bool = False):
        self.stage = stage
        self.restart_required = restart_required
        super().__init__('Browser unavailable; restart required' if restart_required
                         else 'Browser unavailable; request was not replayed')


def _finished(task: asyncio.Future) -> None:
    _pending.discard(task)
    if not task.cancelled():
        # Observe errors even if a caller already returned after cancellation.
        try:
            task.exception()
        except BaseException:
            pass


def track(awaitable: Awaitable[T]) -> asyncio.Future:
    task = asyncio.ensure_future(awaitable)
    _pending.add(task)
    task.add_done_callback(_finished)
    return task


async def bounded(awaitable: Awaitable[T], seconds: float, stage: str) -> T:
    """Bound caller latency without waiting forever for cancellation acknowledgement.

    A coroutine that ignores cancellation may remain active. Such resources must
    be quarantined by the owner, not recycled or represented as terminated.
    This helper does not forcibly terminate a browser or process.
    """
    task = track(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, seconds))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task not in done:
        task.cancel()
        raise BrowserOperationTimeout(stage)
    return task.result()


async def close_page(page, seconds: float = 2.0) -> bool:
    """Closing a page also removes its routes; avoid a separate hanging unroute."""
    try:
        await bounded(page.close(), seconds, 'page_close')
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning('page cleanup failed: %s', type(exc).__name__)
        return False
