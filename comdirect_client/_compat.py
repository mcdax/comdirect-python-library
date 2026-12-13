"""Small asyncio helpers that behave the same on every supported Python.

``asyncio.wait_for`` up to Python 3.11 loses an external cancellation if the
awaited future finished in the same loop iteration: it returns the result
instead of raising ``CancelledError`` (fixed in 3.12, where ``wait_for`` is
built on ``asyncio.timeout``). A background loop or a login cancelled by
``close()``/``logout()`` then keeps running while the canceller waits for
it — a deadlock. The package therefore never uses ``wait_for``.
"""

import asyncio
from typing import Any, Awaitable, Optional, TypeVar

T = TypeVar("T")


async def wait_with_timeout(aw: Awaitable[T], timeout: Optional[float]) -> T:
    """Await ``aw`` for at most ``timeout`` seconds (``None``: no limit).

    Like ``asyncio.wait_for``: on timeout the inner task is cancelled and
    awaited, then ``asyncio.TimeoutError`` is raised (unless it finished
    anyway, then its result counts). Unlike ``wait_for`` on Python <= 3.11,
    an external cancellation of the caller always propagates — even if the
    inner task has just finished, its result is then discarded — and the
    inner task is cancelled and awaited first, so nothing keeps running.
    """
    task = asyncio.ensure_future(aw)
    try:
        # asyncio.wait never swallows a cancellation of the waiting task.
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except BaseException:
        await _cancel_and_drain(task)
        raise
    if task not in done:
        await _cancel_and_drain(task)
        if task.cancelled():
            raise asyncio.TimeoutError
    return task.result()


async def _cancel_and_drain(task: "asyncio.Future[Any]") -> None:
    """Cancel ``task``, wait until it is done and mark its outcome as
    retrieved (no "exception was never retrieved" warning)."""
    task.cancel()
    try:
        if not task.done():
            await asyncio.wait({task})
    finally:
        if task.done() and not task.cancelled():
            task.exception()
