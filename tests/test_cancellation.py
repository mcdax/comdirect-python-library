"""Cancellation must always reach a waiting task.

``asyncio.wait_for`` up to Python 3.11 swallows an external cancellation if
the awaited future finished in the same loop iteration (the result is
returned instead; fixed in 3.12). These tests hit exactly that window: the
inner future is done, but wait_for's internal waiter has not been released
yet. They must pass on every supported Python version and must not hang.
"""

import asyncio
import gc
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeComdirect, login

from comdirect_client import AuthenticationError, http_api
from comdirect_client._compat import wait_with_timeout

PACKAGE = Path(__file__).resolve().parent.parent / "comdirect_client"


async def finish_within(timeout: float, *tasks: "asyncio.Future[Any]") -> None:
    """Fail (instead of hanging) if ``tasks`` do not finish in time.

    Uses ``asyncio.wait`` rather than ``wait_for``: the latter cannot
    enforce a deadline on a task that ignores its cancellation."""
    _, pending = await asyncio.wait(set(tasks), timeout=timeout)
    if pending:
        for task in pending:
            task.cancel()  # release the lock cycle so the teardown can close
        await asyncio.wait(pending, timeout=1)
        pytest.fail(f"deadlock: {len(pending)} task(s) did not finish within {timeout}s")


def cancel_when_inner_just_finished(event: asyncio.Event, task: "asyncio.Future[Any]") -> None:
    """Set ``event`` and cancel ``task`` one callback later: the inner
    ``event.wait()`` task completes first, then ``task`` is cancelled before
    the completion callback of its timeout helper has run."""
    event.set()
    asyncio.get_running_loop().call_soon(task.cancel)


# ---------------------------------------------------------------------------
# The helper itself
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="wait_for is fixed in 3.12")
async def test_canary_old_wait_for_swallows_this_cancellation() -> None:
    """Proves that the trigger below hits the CPython <= 3.11 window."""
    event = asyncio.Event()
    task = asyncio.ensure_future(asyncio.wait_for(event.wait(), 10))
    await asyncio.sleep(0)
    cancel_when_inner_just_finished(event, task)
    assert await task is True  # cancellation lost


async def test_external_cancellation_propagates_when_inner_just_finished() -> None:
    event = asyncio.Event()
    task = asyncio.ensure_future(wait_with_timeout(event.wait(), 10))
    await asyncio.sleep(0)
    cancel_when_inner_just_finished(event, task)
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_external_cancellation_cancels_and_awaits_the_inner_task() -> None:
    started, finished = asyncio.Event(), []

    async def inner() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.append(True)

    task = asyncio.ensure_future(wait_with_timeout(inner(), None))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]  # cleaned up before the cancellation propagated


async def test_timeout_cancels_the_inner_task_and_raises_timeout() -> None:
    cancelled = []

    async def inner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    with pytest.raises(asyncio.TimeoutError):
        await wait_with_timeout(inner(), 0.01)
    assert cancelled == [True]


async def test_result_and_exception_pass_through() -> None:
    async def value() -> int:
        return 42

    async def boom() -> None:
        raise ValueError("inner")

    assert await wait_with_timeout(value(), 1) == 42
    assert await wait_with_timeout(value(), None) == 42
    with pytest.raises(ValueError, match="inner"):
        await wait_with_timeout(boom(), 1)


async def test_inner_result_after_timeout_cancellation_is_returned() -> None:
    """Same as wait_for: an inner task that finishes despite the timeout's
    cancellation delivers its result."""

    async def stubborn() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "finished anyway"
        return "unreachable"

    assert await wait_with_timeout(stubborn(), 0.01) == "finished anyway"


def _slow_cleanup_inner(state: "dict[str, Any]") -> Any:
    """Inner coroutine whose cancellation cleanup itself awaits (like
    httpcore closing a connection) and then fails."""

    async def inner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            state["cleanup_started"] = True
            await state["release"].wait()
            state["cleanup_finished"] = True
            raise ValueError("cleanup failed") from None

    return inner()


def _collect_loop_errors() -> "list[dict[str, Any]]":
    errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
    return errors


async def _wait_until_async(predicate: Any, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            pytest.fail("condition not reached")
        await asyncio.sleep(0.005)


async def test_repeated_cancellation_while_draining_waits_for_inner_task() -> None:
    errors = _collect_loop_errors()
    state: dict[str, Any] = {"release": asyncio.Event()}
    outer = asyncio.ensure_future(wait_with_timeout(_slow_cleanup_inner(state), None))
    await asyncio.sleep(0)
    outer.cancel()
    await _wait_until_async(lambda: state.get("cleanup_started"))
    outer.cancel()  # second cancellation during the drain
    await asyncio.sleep(0)
    assert not outer.done()  # still supervising the inner task
    state["release"].set()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert state.get("cleanup_finished") is True
    gc.collect()
    await asyncio.sleep(0)
    assert not any("never retrieved" in str(ctx.get("message")) for ctx in errors)


async def test_cancellation_during_timeout_cleanup_propagates_after_drain() -> None:
    errors = _collect_loop_errors()
    state: dict[str, Any] = {"release": asyncio.Event()}
    outer = asyncio.ensure_future(wait_with_timeout(_slow_cleanup_inner(state), 0.01))
    await _wait_until_async(lambda: state.get("cleanup_started"))
    outer.cancel()  # external cancellation while the timeout drains
    await asyncio.sleep(0)
    assert not outer.done()
    state["release"].set()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert state.get("cleanup_finished") is True
    gc.collect()
    await asyncio.sleep(0)
    assert not any("never retrieved" in str(ctx.get("message")) for ctx in errors)


@pytest.mark.parametrize("timeout", [0, -1])
async def test_non_positive_timeout_does_not_run_the_awaitable(timeout: float) -> None:
    ran = []

    async def inner() -> int:
        ran.append(True)
        return 1

    with pytest.raises(asyncio.TimeoutError):
        await wait_with_timeout(inner(), timeout)
    assert ran == []


def test_package_does_not_use_asyncio_wait_for() -> None:
    offenders = [
        f"{path.name}:{number}"
        for path in sorted(PACKAGE.glob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "wait_for(" in line and "asyncio" in line and not line.lstrip().startswith("#")
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# Client scenarios that deadlocked on Python 3.11
# ---------------------------------------------------------------------------


async def test_logout_while_the_refresh_loop_is_woken_does_not_hang(
    fake: FakeComdirect, make_client
) -> None:
    """A token change wakes the loop (e.g. a refresh that just stored new
    tokens) in the same iteration in which logout() cancels it."""
    client = make_client()
    await login(client)
    await asyncio.sleep(0.01)  # the loop sleeps with a finite timeout
    loop_task = client._refresh_task
    assert loop_task is not None and not loop_task.done()
    delay = client._loop_delay()
    assert delay is not None and delay > 0

    client._notify_state_change()  # wakes the loop's Event.wait() task first ...
    logout = asyncio.ensure_future(client.logout())  # ... then logout cancels the loop
    await finish_within(2, logout)

    assert logout.result() is True
    assert loop_task.done()
    assert not client.is_authenticated()


async def test_refresh_then_logout_does_not_hang(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    assert await client.refresh_token() is True
    logout = asyncio.ensure_future(client.logout())
    await finish_within(2, logout)
    assert logout.result() is True


async def test_logout_while_the_tan_poll_completes_does_not_deadlock(
    fake: FakeComdirect, make_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """logout() cancels the login in the iteration in which the TAN poll
    returns AUTHENTICATED. The login must stop instead of continuing into
    the lifecycle lock that the logout holds while waiting for it."""
    client = make_client()
    logouts: list[asyncio.Future[bool]] = []

    async def poll_and_logout(ctx: Any, **kwargs: Any) -> str:
        logouts.append(asyncio.ensure_future(client.logout()))
        return "AUTHENTICATED"

    monkeypatch.setattr(http_api, "poll_tan_status", poll_and_logout)
    login_task = asyncio.ensure_future(client.authenticate())
    for _ in range(300):
        if logouts or login_task.done():
            break
        await asyncio.sleep(0.01)
    assert logouts, "the TAN poll was not reached"
    await finish_within(2, login_task, logouts[0])

    with pytest.raises(AuthenticationError, match="aborted by logout"):
        login_task.result()
    assert logouts[0].result() is False
    assert not client.is_authenticated()
    assert fake.count("POST", "/oauth/token", grant="cd_secondary") == 0
