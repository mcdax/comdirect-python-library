"""Lifecycle edge cases: aborted refreshes, close/logout races, persisted
refresh state, stale reauth callbacks and the retry block."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from conftest import FakeComdirect, json_response, login, settle_callbacks
from test_lifecycle import expire_now, refresh_requests, refreshes, wait_for

from comdirect_client import (
    AuthenticationError,
    ClientClosedError,
    RateLimitError,
    RefreshOutcomeUnknownError,
    TokenStorageLockedError,
    TransportError,
)

BALANCES = "GET /api/banking/clients/user/v2/accounts/balances"


def password_grants(fake: FakeComdirect) -> int:
    return fake.count("POST", "/oauth/token", grant="password")


# ---------------------------------------------------------------------------
# An aborted refresh is an unknown outcome — never resent (logout, close)
# ---------------------------------------------------------------------------


async def test_logout_does_not_resend_a_refresh_it_had_to_abort(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client(timeout_seconds=0.05)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_gate = asyncio.Event()  # the refresh hangs on the wire
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    assert await asyncio.wait_for(client.logout(), 2) is True  # access token still valid
    assert await refresh is False
    sent = [f["refresh_token"] for f in refresh_requests(fake)]
    assert len(sent) == 1, sent
    assert fake.count("DELETE", "/oauth/revoke") == 1
    assert not client.is_authenticated()


async def test_logout_after_aborted_refresh_with_expired_access_token_skips_revoke(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client(timeout_seconds=0.05)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_gate = asyncio.Event()
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    expire_now(client)
    assert await asyncio.wait_for(client.logout(), 2) is False
    await refresh
    assert refreshes(fake) == 1
    assert fake.count("DELETE", "/oauth/revoke") == 0  # would only be a 401
    assert not client.is_authenticated()


async def test_cancelled_close_keeps_the_file_until_the_rotation_is_saved(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = str(tmp_path / "tokens.json")
    client = make_client(token_storage_path=path)
    await login(client)
    await client._stop_refresh_task()
    gate = asyncio.Event()
    fake.refresh_gate = gate
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    closing = asyncio.ensure_future(client.close())
    await asyncio.sleep(0.01)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    with pytest.raises(TokenStorageLockedError):  # still ours: the refresh is on the wire
        make_client(token_storage_path=path)
    gate.set()
    assert await refresh is True
    await asyncio.wait_for(client.close(), 2)  # waits for the same cleanup
    successor = make_client(token_storage_path=path)
    assert successor._refresh_token in fake.refresh_tokens
    assert refreshes(fake) == 1


async def test_parallel_close_calls_wait_for_the_same_cleanup(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    gate = asyncio.Event()
    fake.refresh_gate = gate
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    first = asyncio.ensure_future(client.close())
    second = asyncio.ensure_future(client.close())
    await asyncio.sleep(0.02)
    assert not first.done() and not second.done()
    gate.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert await refresh is True


async def test_close_that_aborts_a_refresh_persists_the_unknown_outcome(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = str(tmp_path / "tokens.json")
    client = make_client(token_storage_path=path, timeout_seconds=0.05)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_gate = asyncio.Event()
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    await asyncio.wait_for(client.close(), 2)
    assert await refresh is False
    assert json.loads(Path(path).read_text())["refresh_outcome_unknown"] is True


# ---------------------------------------------------------------------------
# Refresh state survives a restart
# ---------------------------------------------------------------------------


async def test_unknown_refresh_outcome_survives_a_restart(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = str(tmp_path / "tokens.json")
    client = make_client(token_storage_path=path)
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", httpx.ReadTimeout("t"))
    expire_now(client)
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    await client.close()

    reasons: list[str] = []
    successor = make_client(token_storage_path=path, reauth_callback=reasons.append)
    async with successor:
        await asyncio.sleep(0.1)  # the background loop must not resend
        assert refreshes(fake) == 1
        with pytest.raises(RefreshOutcomeUnknownError):
            await successor.get_account_balances()
        assert refreshes(fake) == 1
        await settle_callbacks(successor)
        assert reasons == ["refresh_outcome_unknown"]
        # Explicit resend is allowed; here the server had not processed it.
        assert await successor.refresh_token() is True
        assert refreshes(fake) == 2


async def test_retry_after_survives_a_restart(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = str(tmp_path / "tokens.json")
    client = make_client(token_storage_path=path)
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", json_response(429, {}, {"Retry-After": "100"}))
    assert await client.refresh_token() is False
    await client.close()

    successor = make_client(token_storage_path=path)
    async with successor:
        await asyncio.sleep(0.05)
        assert await successor.refresh_token() is False
        expire_now(successor)
        with pytest.raises(RateLimitError) as exc:
            await successor.get_account_balances()
    assert exc.value.retry_after is not None and 90 < exc.value.retry_after <= 100
    assert refreshes(fake) == 1


# ---------------------------------------------------------------------------
# Logout vs. reauth callbacks and logins
# ---------------------------------------------------------------------------


async def test_waiting_reauth_callback_cannot_undo_a_logout(
    fake: FakeComdirect, make_client
) -> None:
    release = asyncio.Event()
    client = make_client()

    async def reauth(reason: str) -> None:
        await release.wait()
        await client.authenticate()

    client.register_reauth_callback(reauth)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False  # callback now waits
    assert await client.logout() is False  # nothing left to revoke
    release.set()
    await asyncio.sleep(0.05)
    await settle_callbacks(client)
    assert not client.is_authenticated()
    assert password_grants(fake) == 1


async def test_reauth_callback_ignoring_cancellation_cannot_log_in_after_logout(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    outcome: list[str] = []

    async def stubborn(reason: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # misbehaving callback swallows the cancellation
        try:
            await client.authenticate()
        except AuthenticationError:
            outcome.append("refused")

    client.register_reauth_callback(stubborn)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await asyncio.sleep(0.01)
    await asyncio.wait_for(client.logout(), 2)
    await asyncio.wait_for(settle_callbacks(client), 2)
    assert outcome == ["refused"]
    assert not client.is_authenticated()
    assert password_grants(fake) == 1


async def test_callback_may_log_out_and_log_in_again(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    done: list[bool] = []

    async def reauth(reason: str) -> None:
        await client.logout()
        await client.authenticate()
        done.append(True)

    client.register_reauth_callback(reauth)
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await settle_callbacks(client)
    assert done == [True]
    assert client.is_authenticated()


async def test_login_started_right_after_logout_began_is_not_cancelled(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)  # background loop runs: logout's first await cancels it
    logout = asyncio.ensure_future(client.logout())
    await asyncio.sleep(0)
    relogin = asyncio.ensure_future(client.authenticate())
    results = await asyncio.wait_for(asyncio.gather(logout, relogin, return_exceptions=True), 3)
    assert results == [True, None]
    assert client.is_authenticated()
    assert client._access_token in fake.access_tokens


# ---------------------------------------------------------------------------
# Nothing is sent after close() began
# ---------------------------------------------------------------------------


async def test_no_request_is_repeated_after_close_began(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push(BALANCES, json_response(401, {}))
    gate = asyncio.Event()
    fake.refresh_gate = gate
    request = asyncio.ensure_future(client.get_account_balances())
    await asyncio.sleep(0.01)  # 401 received, refresh waits on the gate
    closing = asyncio.ensure_future(client.close())
    await asyncio.sleep(0.01)
    gate.set()
    await closing
    with pytest.raises(ClientClosedError):
        await request
    assert fake.count("GET", "/api/banking/clients/user/v2/accounts/balances") == 1


# ---------------------------------------------------------------------------
# Retry block
# ---------------------------------------------------------------------------


async def test_backoff_survives_many_failures(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    client._refresh_failures = 5000
    client._block_refresh(TransportError("x", request_sent=False))
    await wait_for(lambda: client._refresh_not_before > 0)


@pytest.mark.parametrize("retry_after", ["inf", "1e300"])
async def test_absurd_retry_after_is_capped_and_persisted(
    fake: FakeComdirect, make_client, tmp_path: Path, retry_after: str
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", json_response(429, {}, {"Retry-After": retry_after}))
    assert await client.refresh_token() is False
    assert json.loads(path.read_text())["refresh_not_before"] is not None
    with pytest.raises(RateLimitError) as exc:
        await client._refresh(client._token_generation, force=True)
    assert exc.value.retry_after is not None and exc.value.retry_after <= 86400
