"""Lifecycle reentrancy: logins during logout, close()/logout() and reauth
callbacks, close() racing a logout that already began."""

import asyncio

import httpx
import pytest
from conftest import FakeComdirect, login, settle_callbacks
from test_lifecycle import expire_now, refreshes

from comdirect_client import AuthenticationError, ClientClosedError


def password_grants(fake: FakeComdirect) -> int:
    return fake.count("POST", "/oauth/token", grant="password")


async def hanging_password_grant(request: httpx.Request) -> httpx.Response:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def start_waiting_callback(fake: FakeComdirect, client, callback) -> None:
    """Log in and make a rejected refresh schedule ``callback``."""
    client.register_reauth_callback(callback)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await asyncio.sleep(0.01)  # the callback runs and waits


# ---------------------------------------------------------------------------
# M1: a login requested during logout does not join the cancelled one
# ---------------------------------------------------------------------------


async def test_login_requested_during_logout_does_not_join_the_cancelled_login(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    fake.push("password", hanging_password_grant)
    first = asyncio.ensure_future(client.authenticate())
    await asyncio.sleep(0.01)  # first login hangs in the password grant
    logout = asyncio.ensure_future(client.logout())
    second = asyncio.ensure_future(client.authenticate())
    results = await asyncio.wait_for(
        asyncio.gather(first, logout, second, return_exceptions=True), 3
    )
    assert isinstance(results[0], AuthenticationError)
    assert "aborted by logout()" in str(results[0])
    assert results[1:] == [False, None]
    assert client.is_authenticated()
    assert password_grants(fake) == 2


async def test_close_aborting_the_login_raises_client_closed_in_all_waiters(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    fake.push("password", hanging_password_grant)
    waiters = [asyncio.ensure_future(client.authenticate()) for _ in range(2)]
    await asyncio.sleep(0.01)  # the shared login hangs in the password grant
    await asyncio.wait_for(client.close(), 2)
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, ClientClosedError) for r in results), results


async def test_cancelled_caller_still_gets_cancelled_error_when_logout_aborts_the_login(
    fake: FakeComdirect, make_client
) -> None:
    """A real cancellation of the caller wins, also if logout() cancels the
    shared login in the same moment."""
    client = make_client()
    fake.push("password", hanging_password_grant)
    cancelled = asyncio.ensure_future(client.authenticate())
    other = asyncio.ensure_future(client.authenticate())
    await asyncio.sleep(0.01)
    cancelled.cancel()
    logout = asyncio.ensure_future(client.logout())
    results = await asyncio.wait_for(
        asyncio.gather(cancelled, other, logout, return_exceptions=True), 3
    )
    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], AuthenticationError)
    assert results[2] is False
    assert not client.is_authenticated()


# ---------------------------------------------------------------------------
# M2: close()/logout() cannot be awaited inside a reauth callback
# ---------------------------------------------------------------------------


async def test_close_and_logout_inside_the_reauth_callback_raise(
    fake: FakeComdirect, make_client, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client()
    errors: list[str] = []

    async def reauth(reason: str) -> None:
        for method in (client.close, client.logout):
            try:
                await method()
            except RuntimeError as e:
                errors.append(str(e))

    await start_waiting_callback(fake, client, reauth)
    await asyncio.wait_for(settle_callbacks(client), 2)
    assert len(errors) == 2
    assert "close() cannot be awaited inside the reauth callback" in errors[0]
    assert "asyncio.create_task(client.logout())" in errors[1]
    # The hint also reaches the log (the callback wrapper logs only the type).
    assert "use asyncio.create_task(client.close()) instead" in caplog.text
    await client.authenticate()  # the client is still open and usable
    assert client.is_authenticated()


@pytest.mark.parametrize("await_task", [False, True])
async def test_callback_may_schedule_close_as_a_task(
    fake: FakeComdirect, make_client, await_task: bool
) -> None:
    """close() in its own task cancels the callback, but the cleanup completes
    (also when the callback awaits that task)."""
    client = make_client()

    async def reauth(reason: str) -> None:
        task = asyncio.create_task(client.close())
        if await_task:
            await task

    await start_waiting_callback(fake, client, reauth)
    await asyncio.wait_for(settle_callbacks(client), 2)
    await asyncio.wait_for(client.close(), 2)  # joins the scheduled cleanup
    with pytest.raises(ClientClosedError):
        await client.authenticate()


async def test_callback_may_schedule_logout_as_a_task(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    scheduled: list[asyncio.Task[bool]] = []

    async def reauth(reason: str) -> None:
        scheduled.append(asyncio.create_task(client.logout()))

    await start_waiting_callback(fake, client, reauth)
    assert await asyncio.wait_for(scheduled[0], 2) is False  # tokens were already dropped
    await client.authenticate()  # a stale-callback check does not block a later login
    assert client.is_authenticated()


# ---------------------------------------------------------------------------
# M3: close() lets a logout that already began refresh and revoke
# ---------------------------------------------------------------------------


async def test_close_lets_a_started_logout_refresh_and_revoke(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    expire_now(client)
    results = await asyncio.wait_for(asyncio.gather(client.logout(), client.close()), 3)
    assert results == [True, None]
    assert refreshes(fake) == 1
    assert fake.count("DELETE", "/oauth/revoke") == 1
    assert not client.is_authenticated()
