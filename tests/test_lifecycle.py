"""Lifecycle races: single-flight refresh, close, logout, uncertain refresh
outcomes, the background loop and the reauth callback contract."""

import asyncio
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import FakeComdirect, json_response, login, settle_callbacks

from comdirect_client import (
    AuthenticationError,
    ClientClosedError,
    ComdirectAPIError,
    RateLimitError,
    RefreshOutcomeUnknownError,
    TokenExpiredError,
    TokenStorageError,
    TokenStorageLockedError,
)
from comdirect_client.auth_flow import AuthResult

REFRESH_PATH = "/oauth/token"


def expire_now(client) -> None:
    client._token_expiry = datetime.now(timezone.utc) - timedelta(seconds=1)


def refresh_requests(fake: FakeComdirect) -> list[dict[str, str]]:
    forms = []
    for r in fake.requests:
        if r.method == "POST" and r.url.path == REFRESH_PATH:
            form = {k: v[0] for k, v in urllib.parse.parse_qs(r.content.decode()).items()}
            if form.get("grant_type") == "refresh_token":
                forms.append(form)
    return forms


def refreshes(fake: FakeComdirect) -> int:
    return len(refresh_requests(fake))


async def wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


def apply_new_login(client, fake: FakeComdirect) -> None:
    """Apply a completed login synchronously (what authenticate() does at its end)."""
    body = fake.issue_banking_tokens()
    client._set_tokens(
        AuthResult(
            access_token=body["access_token"],
            refresh_token=body["refresh_token"],
            expires_in=body["expires_in"],
        )
    )


def gated(event: asyncio.Event, response: httpx.Response):
    async def handler(request: httpx.Request) -> httpx.Response:
        await event.wait()
        return response

    return handler


# ---------------------------------------------------------------------------
# H1 single-flight across generations
# ---------------------------------------------------------------------------


async def test_refresh_scheduled_for_old_generation_never_sends_new_token(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_delay = 0.01  # the race needs a real suspension during the POST
    first = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0)  # refresh for generation A is scheduled, not yet running
    apply_new_login(client, fake)  # login B completes in between
    new_refresh = client._refresh_token
    second = asyncio.ensure_future(client.refresh_token())
    assert await first is True
    assert await second is True
    sent = [f["refresh_token"] for f in refresh_requests(fake)]
    assert sent.count(new_refresh) == 1, sent


# ---------------------------------------------------------------------------
# H2 use after close
# ---------------------------------------------------------------------------


async def test_refresh_token_after_close_raises_without_request(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client.close()
    with pytest.raises(ClientClosedError):
        await client.refresh_token()
    assert refreshes(fake) == 0


async def test_late_401_after_close_does_not_refresh(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    gate = asyncio.Event()
    fake.push(
        "GET /api/banking/clients/user/v2/accounts/balances",
        gated(gate, json_response(401, {})),
    )
    request = asyncio.ensure_future(client.get_account_balances())
    await asyncio.sleep(0.01)
    await client.close()
    gate.set()
    with pytest.raises(ClientClosedError):
        await request
    assert refreshes(fake) == 0


async def test_close_persists_an_in_flight_rotation_before_releasing_the_file(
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
    with pytest.raises(TokenStorageLockedError):  # still ours while the refresh runs
        make_client(token_storage_path=path)
    gate.set()
    await closing
    await refresh
    successor = make_client(token_storage_path=path)
    assert successor._refresh_token in fake.refresh_tokens  # rotated token was saved


# ---------------------------------------------------------------------------
# H3 uncertain refresh outcome, shared retry block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("read timeout"),
        httpx.RemoteProtocolError("eof"),
        json_response(503, {}),
        json_response(500, {}),
        json_response(408, {}),
        json_response(200, {"access_token": "x", "token_type": "bearer"}),
    ],
    ids=["read-timeout", "eof", "503", "500", "408", "malformed-200"],
)
async def test_uncertain_refresh_is_never_resent_automatically(
    fake: FakeComdirect, make_client, failure
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await client._stop_refresh_task()
    old_refresh = client._refresh_token
    fake.push("refresh", failure)
    expire_now(client)
    client._start_refresh_task()
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    await asyncio.sleep(0.1)  # give the background loop every chance to resend
    assert refreshes(fake) == 1
    assert client._refresh_token == old_refresh  # kept, not dropped
    await settle_callbacks(client)
    assert reasons == ["refresh_outcome_unknown"]
    # Further requests fail fast without sending the token again.
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    assert refreshes(fake) == 1


async def test_explicit_refresh_token_may_resend_after_uncertain_outcome(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", httpx.ReadTimeout("t"))  # server did not process it
    assert await client.refresh_token() is False
    assert await client.refresh_token() is True  # documented opt-in resend
    assert refreshes(fake) == 2
    await client.get_account_balances()


async def test_retry_after_blocks_every_caller_including_the_loop(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", json_response(429, {}, {"Retry-After": "100"}))
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) == 1)
    await asyncio.sleep(0.15)  # the loop's own backoff is 0.01-0.02 s in tests
    assert refreshes(fake) == 1
    with pytest.raises(RateLimitError) as exc:
        await client.get_account_balances()
    assert exc.value.retry_after is not None and 90 < exc.value.retry_after <= 100
    assert await client.refresh_token() is False
    assert refreshes(fake) == 1
    assert client.is_authenticated()


async def test_connect_errors_back_off_and_recover_in_the_background(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", *[httpx.ConnectError("refused") for _ in range(4)])
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) >= 5 and client._refresh_token in fake.refresh_tokens)
    assert client._refresh_task is not None and not client._refresh_task.done()


# ---------------------------------------------------------------------------
# M1 refresh error classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "exc_type"),
    [
        (json_response(401, {"error": "invalid_client"}), AuthenticationError),
        (json_response(400, {"error": "unauthorized_client"}), AuthenticationError),
        (json_response(400, {"error": "invalid_request"}), AuthenticationError),
        (json_response(403, {}), ComdirectAPIError),
        (json_response(404, {}), ComdirectAPIError),
    ],
)
async def test_refresh_errors_that_do_not_prove_a_dead_token_keep_it(
    fake: FakeComdirect, make_client, response, exc_type
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await client._stop_refresh_task()
    old_refresh = client._refresh_token
    fake.push("refresh", response)
    expire_now(client)
    with pytest.raises(exc_type) as exc:
        await client.get_account_balances()
    assert not isinstance(exc.value, TokenExpiredError)
    assert client._refresh_token == old_refresh
    await settle_callbacks(client)
    assert reasons == []


@pytest.mark.parametrize(
    "response",
    [
        json_response(
            400,
            {
                "error": "invalid_grant",
                "messages": [{"severity": "ERROR", "key": "token.expired"}],
            },
        ),
        json_response(401, {"error": "invalid_grant"}),
        json_response(401, {"error": "invalid_token"}),
        httpx.Response(401),
    ],
    ids=["400-invalid_grant", "401-invalid_grant", "401-invalid_token", "401-empty"],
)
async def test_rejected_refresh_token_drops_tokens(
    fake: FakeComdirect, make_client, response
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", response)
    expire_now(client)
    with pytest.raises(TokenExpiredError) as exc:
        await client.get_account_balances()
    assert not client.is_authenticated()
    if response.status_code == 400:
        assert exc.value.message_keys == ["token.expired"]  # BusinessMessages kept
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]


# ---------------------------------------------------------------------------
# H4 / H5 logout
# ---------------------------------------------------------------------------


async def test_cancelled_logout_still_clears_locally(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    gate = asyncio.Event()
    fake.push("DELETE /oauth/revoke", gated(gate, httpx.Response(204)))
    task = asyncio.ensure_future(client.logout())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client.is_authenticated()
    assert not path.exists()


async def test_login_started_during_logout_survives_it(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    gate = asyncio.Event()
    fake.push("DELETE /oauth/revoke", gated(gate, httpx.Response(204)))
    logout = asyncio.ensure_future(client.logout())
    await asyncio.sleep(0.01)
    relogin = asyncio.ensure_future(client.authenticate())
    await asyncio.sleep(0.1)  # the new login finishes while the revoke hangs
    gate.set()
    assert await logout is True
    await relogin
    assert client.is_authenticated()
    assert client._access_token in fake.access_tokens


async def test_logout_waits_for_running_refresh_and_revokes_the_newest_token(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    original = client._access_token
    gate = asyncio.Event()
    fake.refresh_gate = gate
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    logout = asyncio.ensure_future(client.logout())
    await asyncio.sleep(0.01)
    gate.set()
    assert await logout is True
    await refresh
    revoke = [r for r in fake.requests if r.url.path == "/oauth/revoke"][-1]
    rotated = revoke.headers["authorization"].removeprefix("Bearer ")
    assert rotated != original  # revoked after the refresh finished ...
    assert rotated not in fake.access_tokens  # ... and the rotated token is gone
    assert refreshes(fake) == 1
    assert not client.is_authenticated()


async def test_logout_refreshes_an_expired_access_token_before_revoking(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.access_tokens.clear()  # server-side expiry
    expire_now(client)
    assert await client.logout() is True
    assert refreshes(fake) == 1
    assert fake.refresh_tokens == set()


async def test_logout_with_unconfirmed_revoke_returns_false(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    fake.push("DELETE /oauth/revoke", json_response(401, {"error": "invalid_token"}))
    assert await client.logout() is False
    assert not client.is_authenticated()


async def test_logout_reports_undeletable_token_file(
    fake: FakeComdirect, make_client, tmp_path: Path, monkeypatch
) -> None:
    client = make_client(token_storage_path=str(tmp_path / "tokens.json"))
    await login(client)

    def boom() -> None:
        raise TokenStorageError("cannot delete")

    monkeypatch.setattr(client._token_storage, "clear_tokens", boom)
    with pytest.raises(TokenStorageError):
        await client.logout()
    assert not client.is_authenticated()  # memory is cleared regardless


# ---------------------------------------------------------------------------
# H6 background loop after reauth / expiry changes
# ---------------------------------------------------------------------------


async def test_background_refresh_continues_after_callback_reauth(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client(token_refresh_threshold_seconds=1)

    async def reauth(reason: str) -> None:
        fake.expires_in = 2
        await client.authenticate()

    client.register_reauth_callback(reauth)
    await login(client)
    fake.refresh_tokens.clear()  # next refresh is rejected
    expire_now(client)
    client._notify_state_change()
    await wait_for(lambda: refreshes(fake) >= 1)
    await settle_callbacks(client)
    assert client.is_authenticated()
    # The re-login's tokens (2 s lifetime) are refreshed by the background loop.
    await wait_for(lambda: refreshes(fake) >= 2, timeout=3)
    assert client._refresh_task is not None and not client._refresh_task.done()


async def test_new_expiry_wakes_a_sleeping_loop(fake: FakeComdirect, make_client) -> None:
    fake.expires_in = 3600
    client = make_client(token_refresh_threshold_seconds=1)
    await login(client)
    await asyncio.sleep(0.02)  # loop sleeps for about an hour
    fake.expires_in = 2
    assert await client.refresh_token() is True  # new expiry in 2 s
    await wait_for(lambda: refreshes(fake) >= 2, timeout=3)


# ---------------------------------------------------------------------------
# M10 reauth callback contract
# ---------------------------------------------------------------------------


async def test_reauth_callback_may_return_any_awaitable(fake: FakeComdirect, make_client) -> None:
    awaited: list[bool] = []

    class Awaitable:
        def __await__(self):
            awaited.append(True)
            yield from asyncio.sleep(0).__await__()

    client = make_client(reauth_callback=lambda reason: Awaitable())
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await settle_callbacks(client)
    assert awaited == [True]


async def test_reauth_callback_does_not_block_failing_requests(
    fake: FakeComdirect, make_client
) -> None:
    release = asyncio.Event()

    async def slow(reason: str) -> None:
        await release.wait()

    client = make_client(reauth_callback=slow)
    await login(client)
    fake.refresh_tokens.clear()
    assert await asyncio.wait_for(client.refresh_token(), 1) is False
    release.set()
    await settle_callbacks(client)


# ---------------------------------------------------------------------------
# Retry waits, blocks and loop robustness
# ---------------------------------------------------------------------------


async def test_new_login_during_retry_wait_cancels_the_old_refresh(
    fake: FakeComdirect, make_client, monkeypatch
) -> None:
    from comdirect_client import client as client_module

    monkeypatch.setattr(client_module, "_REFRESH_RETRY_BASE_DELAY", 0.05)
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    old_refresh = client._refresh_token
    fake.push("refresh", httpx.ConnectError("refused"))
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)  # first attempt failed, waiting to retry
    apply_new_login(client, fake)
    new_refresh = client._refresh_token
    assert await refresh is True  # superseded by the newer tokens
    sent = [f["refresh_token"] for f in refresh_requests(fake)]
    assert sent == [old_refresh]
    assert client._refresh_token == new_refresh


async def test_close_during_retry_wait_sends_nothing_more(
    fake: FakeComdirect, make_client, monkeypatch
) -> None:
    from comdirect_client import client as client_module

    monkeypatch.setattr(client_module, "_REFRESH_RETRY_BASE_DELAY", 0.05)
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", httpx.ConnectError("refused"))
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    await client.close()
    with pytest.raises(ClientClosedError):
        await refresh
    assert refreshes(fake) == 1


@pytest.mark.parametrize(
    ("failure", "exc_type"),
    [
        (httpx.ConnectError("refused"), "TransportError"),
        (json_response(401, {"error": "invalid_client"}), "AuthenticationError"),
    ],
)
async def test_refresh_block_applies_to_requests_without_sending(
    fake: FakeComdirect, make_client, monkeypatch, failure, exc_type
) -> None:
    from comdirect_client import client as client_module

    monkeypatch.setattr(client_module, "_LOOP_BACKOFF_INITIAL", 60.0)
    monkeypatch.setattr(client_module, "_LOOP_BACKOFF_MAX", 60.0)
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", *[failure for _ in range(3)])
    expire_now(client)
    with pytest.raises(ComdirectAPIError):
        await client.get_account_balances()
    sent = refreshes(fake)
    with pytest.raises(ComdirectAPIError, match="paused") as exc:
        await client.get_account_balances()
    assert type(exc.value).__name__ == exc_type
    assert refreshes(fake) == sent
    assert client.is_authenticated()


async def test_requests_needing_a_refresh_during_logout_fail_fast(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    gate = asyncio.Event()
    fake.push("DELETE /oauth/revoke", gated(gate, httpx.Response(204)))
    logout = asyncio.ensure_future(client.logout())
    await asyncio.sleep(0.01)
    expire_now(client)
    with pytest.raises(TokenExpiredError, match="Logout in progress"):
        await client.get_account_balances()
    gate.set()
    assert await logout is True
    assert refreshes(fake) == 0


async def test_logout_when_the_refresh_before_revoke_is_rejected(
    fake: FakeComdirect, make_client
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await client._stop_refresh_task()
    fake.access_tokens.clear()
    fake.refresh_tokens.clear()
    expire_now(client)
    assert await client.logout() is False
    assert fake.count("DELETE", "/oauth/revoke") == 0
    await settle_callbacks(client)
    assert reasons == []  # no reauth prompt for a logout


async def test_loop_survives_unexpected_errors(
    fake: FakeComdirect, make_client, monkeypatch
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    real_refresh = client._refresh
    calls: list[int] = []

    async def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bug")
        return await real_refresh(*args, **kwargs)

    monkeypatch.setattr(client, "_refresh", flaky)
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) == 1)
    assert len(calls) == 2


async def test_close_cancels_a_running_reauth_callback(fake: FakeComdirect, make_client) -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def callback(reason: str) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    client = make_client(reauth_callback=callback)
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await asyncio.wait_for(started.wait(), 1)
    await client.close()
    assert cancelled.is_set()


async def test_missing_reauth_callback_is_logged(fake: FakeComdirect, make_client, caplog) -> None:
    client = make_client()
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    assert "no callback registered" in caplog.text
