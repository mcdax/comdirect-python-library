"""Cancellation must always reach a waiting task.

``asyncio.wait_for`` on Python 3.11 swallows an external cancellation if the
awaited future finished in the same loop iteration (the result is returned
instead; fixed in 3.12). The package therefore uses ``asyncio.timeout()``,
which runs the awaited code in the caller's task, so there is no inner task
whose completion could hide the cancellation. These tests hit exactly that
window. They must pass on every supported Python version and must not hang.
"""

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeComdirect, login

from comdirect_client import AuthenticationError, http_api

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


# ---------------------------------------------------------------------------
# Why asyncio.timeout() and not asyncio.wait_for()
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="wait_for is fixed in 3.12")
async def test_canary_old_wait_for_swallows_this_cancellation() -> None:
    """Proves that the trigger hits the CPython 3.11 window: wait_for's inner
    task completes first, then the outer task is cancelled before wait_for
    has seen the completion — the accepted cancellation is lost."""
    event = asyncio.Event()
    task = asyncio.ensure_future(asyncio.wait_for(event.wait(), 10))
    await asyncio.sleep(0)
    event.set()
    accepted: list[bool] = []
    asyncio.get_running_loop().call_soon(lambda: accepted.append(task.cancel()))
    assert await task is True  # cancellation lost ...
    assert accepted == [True]  # ... although it was accepted


async def test_asyncio_timeout_keeps_a_cancellation_that_meets_a_finished_wait() -> None:
    """The same window with asyncio.timeout(): the awaited event is set (its
    future done, the task's wakeup pending) when the task is cancelled."""

    async def body() -> bool:
        async with asyncio.timeout(10):
            return await event.wait()

    for _ in range(50):
        event = asyncio.Event()
        task = asyncio.ensure_future(body())
        await asyncio.sleep(0)
        event.set()
        assert task.cancel() is True
        with pytest.raises(asyncio.CancelledError):
            await task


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
    answers AUTHENTICATED (the poll's future is done, the login task's wakeup
    still pending). The login must stop instead of continuing into the
    lifecycle lock that the logout holds while waiting for it."""
    client = make_client()
    logouts: list[asyncio.Future[bool]] = []

    async def poll_and_logout(ctx: Any, **kwargs: Any) -> str:
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[str] = loop.create_future()

        def answer_and_logout() -> None:
            # The logout's first step is queued before the login's wakeup, so
            # it cancels the login after the answer arrived but before the
            # login saw it.
            logouts.append(asyncio.ensure_future(client.logout()))
            answer.set_result("AUTHENTICATED")

        loop.call_soon(answer_and_logout)
        return await answer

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
