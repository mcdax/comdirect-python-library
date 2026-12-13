"""Token refresh, 401 handling, concurrency and the background refresh loop."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import ACCOUNT_ID, FakeComdirect, json_response, login, settle_callbacks

from comdirect_client import (
    NetworkTimeoutError,
    RateLimitError,
    ServerError,
    TokenExpiredError,
    TransportError,
)

BALANCES = "GET /api/banking/clients/user/v2/accounts/balances"


def expire_soon(client, seconds: float = 30) -> None:
    client._token_expiry = datetime.now(UTC) + timedelta(seconds=seconds)


def expire_now(client) -> None:
    client._token_expiry = datetime.now(UTC) - timedelta(seconds=1)


def refreshes(fake: FakeComdirect) -> int:
    return fake.count("POST", "/oauth/token", grant="refresh_token")


async def stop_background(client) -> None:
    await client._stop_refresh_task()


# ---------------------------------------------------------------------------
# Explicit refresh
# ---------------------------------------------------------------------------


async def test_refresh_rotates_tokens(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    old_access, old_refresh = client._access_token, client._refresh_token
    assert await client.refresh_token() is True
    assert client._access_token != old_access
    assert client._refresh_token != old_refresh
    assert old_refresh not in fake.refresh_tokens


async def test_refresh_without_refresh_token_returns_false(make_client) -> None:
    client = make_client()
    assert await client.refresh_token() is False


async def test_rejected_refresh_drops_tokens_and_calls_callback_once(
    fake: FakeComdirect, make_client
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    fake.refresh_tokens.clear()  # server forgot our refresh token
    assert await client.refresh_token() is False
    assert not client.is_authenticated()
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]


async def test_refresh_401_without_error_code_is_permanent_too(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    fake.push("refresh", httpx.Response(401))
    assert await client.refresh_token() is False
    assert not client.is_authenticated()


async def test_refresh_401_invalid_client_keeps_tokens(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.push("refresh", json_response(401, {"error": "invalid_client"}))
    assert await client.refresh_token() is False
    assert client.is_authenticated()


async def test_async_reauth_callback(fake: FakeComdirect, make_client) -> None:
    reasons: list[str] = []

    async def callback(reason: str) -> None:
        await asyncio.sleep(0)
        reasons.append(reason)

    client = make_client(reauth_callback=callback)
    await login(client)
    fake.refresh_tokens.clear()
    await client.refresh_token()
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]


async def test_reauth_callback_errors_are_swallowed(
    fake: FakeComdirect, make_client, caplog
) -> None:
    def broken(reason: str) -> None:
        raise RuntimeError("bug")

    client = make_client(reauth_callback=broken)
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await settle_callbacks(client)
    assert "Error in reauth callback" in caplog.text


async def test_reauth_callback_can_log_in_again_without_losing_new_tokens(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()

    async def callback(reason: str) -> None:
        await client.authenticate()

    client.register_reauth_callback(callback)
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    await settle_callbacks(client)  # the callback runs in its own task
    # The callback's fresh login survived.
    assert client.is_authenticated()
    assert client._access_token in fake.access_tokens
    await client.get_account_balances()


# ---------------------------------------------------------------------------
# Transient vs. permanent refresh failures
# ---------------------------------------------------------------------------


TRANSIENT_FAILURES = [
    httpx.ConnectError("refused"),
    httpx.ConnectTimeout("connect timeout"),
    httpx.ReadTimeout("read timeout"),
    httpx.RemoteProtocolError("eof"),
    json_response(500, {}),
    json_response(502, {}),
    json_response(503, {}),
    json_response(408, {}),
    json_response(429, {}, {"Retry-After": "0"}),
    json_response(429, {}),
    json_response(200, {"access_token": "x", "token_type": "bearer"}),  # malformed 200
]


@pytest.mark.parametrize("first_failure", TRANSIENT_FAILURES)
async def test_transient_refresh_failures_are_retried(
    fake: FakeComdirect, make_client, first_failure
) -> None:
    client = make_client()
    await login(client)
    fake.push("refresh", first_failure)
    assert await client.refresh_token() is True
    assert refreshes(fake) == 2
    assert client._refresh_token in fake.refresh_tokens


async def test_retry_of_a_processed_refresh_is_rejected_and_drops_tokens(
    fake: FakeComdirect, make_client
) -> None:
    """The server rotated the tokens, but the answer was lost. The retry
    resends the used refresh token: 400 invalid_grant, same end state as a
    rejected refresh token (live: nothing else breaks)."""
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)

    def processed_then_lost(request: httpx.Request) -> httpx.Response:
        fake.refresh_tokens.clear()
        fake.issue_banking_tokens(rotate=True)
        raise httpx.ReadTimeout("answer lost")

    fake.push("refresh", processed_then_lost)
    assert await client.refresh_token() is False
    assert refreshes(fake) == 2
    assert not client.is_authenticated()
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]


async def test_retry_waits_for_retry_after(fake: FakeComdirect, make_client, monkeypatch) -> None:
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    client = make_client()
    await login(client)
    await stop_background(client)
    monkeypatch.setattr("comdirect_client.client.asyncio.sleep", recording_sleep)
    fake.push("refresh", json_response(429, {}, {"Retry-After": "7"}), json_response(503, {}))
    assert await client.refresh_token() is True
    assert sleeps[:2] == [7.0, 0.002]  # Retry-After, then the doubled base delay
    assert refreshes(fake) == 3


async def test_retry_count_is_bounded_and_pauses_everyone(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    fake.push("refresh", *[json_response(503, {}) for _ in range(10)])
    assert await client.refresh_token() is False
    assert refreshes(fake) == 3  # 1 + 2 retries
    assert client.is_authenticated()  # tokens kept
    # Paused: neither refresh_token() nor a request sends another refresh.
    assert await client.refresh_token() is False
    expire_now(client)
    with pytest.raises(ServerError, match="paused"):
        await client.get_account_balances()
    assert refreshes(fake) == 3


async def test_pause_after_a_timeout_keeps_the_transport_error_type(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    fake.push("refresh", *[httpx.ReadTimeout("t") for _ in range(3)])
    expire_now(client)
    with pytest.raises(NetworkTimeoutError):
        await client.get_account_balances()
    with pytest.raises(TransportError, match="paused") as exc:
        await client.get_account_balances()
    assert exc.value.request_sent is False
    assert refreshes(fake) == 3


async def test_long_retry_after_is_not_waited_for(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.push("refresh", json_response(429, {}, {"Retry-After": "3600"}))
    expire_now(client)
    with pytest.raises(RateLimitError) as exc:
        await client.get_account_balances()
    assert exc.value.retry_after == 3600
    assert refreshes(fake) == 1


async def test_transient_refresh_failure_uses_still_valid_token(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    expire_soon(client, 60)  # inside the 120 s threshold but still valid
    fake.push("refresh", *[json_response(500, {}) for _ in range(3)])
    balances = await client.get_account_balances()
    assert len(balances) == 1
    assert refreshes(fake) == 3


# ---------------------------------------------------------------------------
# 401 handling in the central request function
# ---------------------------------------------------------------------------


async def test_401_triggers_one_refresh_and_one_retry(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.access_tokens.clear()  # server-side expiry our clock does not know about
    balances = await client.get_account_balances()
    assert len(balances) == 1
    assert refreshes(fake) == 1
    assert fake.count("GET", "/api/banking/clients/user/v2/accounts/balances") == 2


async def test_second_401_raises_but_keeps_tokens(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.push(BALANCES, json_response(401, {}), json_response(401, {}))
    with pytest.raises(TokenExpiredError, match="even after a refresh") as exc:
        await client.get_account_balances()
    assert exc.value.status_code == 401
    assert refreshes(fake) == 1
    assert client.is_authenticated()


async def test_401_with_rejected_refresh_drops_tokens(fake: FakeComdirect, make_client) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    fake.access_tokens.clear()
    fake.refresh_tokens.clear()
    with pytest.raises(TokenExpiredError):
        await client.get_account_balances()
    assert not client.is_authenticated()
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]
    # Further calls fail fast without network traffic.
    n = len(fake.requests)
    with pytest.raises(TokenExpiredError, match="Not authenticated"):
        await client.get_account_balances()
    assert len(fake.requests) == n


async def test_request_that_raced_a_refresh_repeats_with_the_new_token(
    fake: FakeComdirect, make_client
) -> None:
    """Live: a refresh invalidates all older access tokens. Request A was sent
    with generation N; a refresh to N+1 completes while A is in flight; A gets
    401 and repeats with the N+1 token without refreshing again."""
    client = make_client()
    await login(client)
    await stop_background(client)
    old_token = client._access_token
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_balances(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        if fake._bearer(request) not in fake.access_tokens:  # checked on arrival
            return httpx.Response(401)
        return fake._api(request)

    fake.push(BALANCES, slow_balances)
    request_a = asyncio.ensure_future(client.get_account_balances())
    await started.wait()
    assert await client.refresh_token() is True  # N -> N+1
    assert old_token not in fake.access_tokens
    release.set()
    assert len(await request_a) == 1
    assert refreshes(fake) == 1  # no second refresh
    sent = [r for r in fake.requests if r.url.path.endswith("/accounts/balances")]
    assert [r.headers["authorization"] for r in sent] == [
        f"Bearer {old_token}",
        f"Bearer {client._access_token}",
    ]


async def test_old_access_token_is_rejected_after_a_refresh(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    old_token = client._access_token
    assert await client.refresh_token() is True
    response = await client._http_client.get(
        "https://api.comdirect.de/api/banking/clients/user/v2/accounts/balances",
        headers={"Authorization": f"Bearer {old_token}"},
    )
    assert response.status_code == 401 and response.content == b""
    assert len(await client.get_account_balances()) == 1


async def test_concurrent_401s_share_one_refresh(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.access_tokens.clear()
    results = await asyncio.gather(*(client.get_account_balances() for _ in range(10)))
    assert all(len(r) == 1 for r in results)
    assert refreshes(fake) == 1


async def test_concurrent_requests_near_expiry_share_one_refresh(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    expire_now(client)
    gate = asyncio.Event()
    fake.refresh_gate = gate
    tasks = [asyncio.ensure_future(client.get_account_balances()) for _ in range(10)]
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(*tasks)
    assert refreshes(fake) == 1


async def test_concurrent_rejected_refresh_calls_callback_once(
    fake: FakeComdirect, make_client
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await stop_background(client)
    expire_now(client)
    fake.refresh_tokens.clear()
    results = await asyncio.gather(
        *(client.get_account_balances() for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, TokenExpiredError) for r in results)
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]
    assert refreshes(fake) == 1


async def test_refresh_result_discarded_after_concurrent_login(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    gate = asyncio.Event()
    fake.refresh_gate = gate
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    fake.refresh_gate = None
    await client.authenticate()  # new login while the refresh hangs
    new_token = client._access_token
    gate.set()
    assert await refresh is True
    assert client._access_token == new_token


async def test_rejected_refresh_after_concurrent_login_keeps_new_tokens(
    fake: FakeComdirect, make_client
) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await stop_background(client)
    gate = asyncio.Event()
    fake.refresh_gate = gate
    fake.push("refresh", json_response(400, {"error": "invalid_grant"}))
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    fake.refresh_gate = None
    await client.authenticate()
    gate.set()
    await refresh
    assert client.is_authenticated()
    assert reasons == []


# ---------------------------------------------------------------------------
# Background refresh loop
# ---------------------------------------------------------------------------


async def wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


async def test_background_refresh_runs_after_login(fake: FakeComdirect, make_client) -> None:
    fake.expires_in = 2
    client = make_client(token_refresh_threshold_seconds=1)
    await login(client)
    assert client._refresh_task is not None
    await wait_for(lambda: refreshes(fake) >= 1)


async def test_background_refresh_retries_transient_errors(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await stop_background(client)
    fake.push("refresh", httpx.ConnectError("refused"), httpx.ReadTimeout("t"))
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) >= 3 and client._refresh_token in fake.refresh_tokens)
    assert client._refresh_task is not None and not client._refresh_task.done()


async def test_background_refresh_pauses_and_recovers(fake: FakeComdirect, make_client) -> None:
    """After the retries are used up the loop pauses (tokens kept), then tries
    again with fresh retries."""
    client = make_client()
    await login(client)
    await stop_background(client)
    fake.push("refresh", *[json_response(503, {}) for _ in range(4)])
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) == 5 and client._refresh_token in fake.refresh_tokens)
    assert client._refresh_failures == 0  # new tokens end the pause


async def test_background_refresh_idles_after_rejection(fake: FakeComdirect, make_client) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await stop_background(client)
    fake.refresh_tokens.clear()
    expire_now(client)
    client._start_refresh_task()
    await wait_for(lambda: refreshes(fake) == 1 and not client.is_authenticated())
    await settle_callbacks(client)
    assert reasons == ["automatic_refresh_failed"]
    await asyncio.sleep(0.05)
    assert refreshes(fake) == 1  # no retries without tokens ...
    task = client._refresh_task
    assert task is not None and not task.done()  # ... but alive for the next login


async def test_background_refresh_resumes_on_context_entry_after_restore(
    fake: FakeComdirect, make_client, tmp_path
) -> None:
    path = str(tmp_path / "tokens.json")
    first = make_client(token_storage_path=path)
    await login(first)
    await first.close()

    second = make_client(token_storage_path=path)
    assert second.is_authenticated()
    assert second._refresh_task is None  # no loop at construction time
    expire_now(second)
    async with second:
        assert second._refresh_task is not None
        await wait_for(lambda: refreshes(fake) >= 1)
    assert second._refresh_token in fake.refresh_tokens


async def test_effective_threshold_is_capped_by_lifetime(fake: FakeComdirect, make_client) -> None:
    fake.expires_in = 60
    client = make_client(token_refresh_threshold_seconds=3600)
    await login(client)
    assert client._effective_threshold() == 30
    assert 25 < client._seconds_until_refresh() <= 30


async def test_client_without_tokens_raises_not_authenticated(make_client) -> None:
    client = make_client()
    with pytest.raises(TokenExpiredError, match="Not authenticated"):
        await client.get_transactions(ACCOUNT_ID)


async def test_401_on_new_tokens_does_not_join_stale_refresh(
    fake: FakeComdirect, make_client
) -> None:
    """A refresh still running for replaced tokens must not satisfy a 401 on
    the new tokens."""
    client = make_client()
    await login(client)
    await stop_background(client)
    gate = asyncio.Event()
    fake.refresh_gate = gate
    stale = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    fake.refresh_gate = None
    await client.authenticate()
    fake.access_tokens.discard(client._access_token)  # new token rejected once
    # Joining the stale (gated) refresh would hang here.
    balances = await asyncio.wait_for(client.get_account_balances(), 2)
    assert len(balances) == 1
    gate.set()
    await stale
    assert refreshes(fake) == 2
