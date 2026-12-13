"""End-to-end login flow against the fake comdirect API (MockTransport)."""

import asyncio
import json
import re

import httpx
import pytest
from conftest import (
    AUTH_ID,
    CHALLENGE_ID,
    PASSWORD,
    SESSION_UUID,
    FakeComdirect,
    json_response,
    login,
)

from comdirect_client import (
    AuthenticationError,
    RateLimitError,
    ServerError,
    SessionActivationError,
    TANTimeoutError,
)
from comdirect_client.auth_flow import AuthResult

SESSIONS = "/api/session/clients/user/v1/sessions"
OWN = {"identifier": SESSION_UUID}


async def test_full_login_flow(fake: FakeComdirect, make_client) -> None:
    events: list[tuple[str, dict]] = []
    client = make_client(tan_status_callback=lambda s, d: events.append((s, d)))

    await login(client)

    order = [(r.method, r.url.path) for r in fake.requests]
    assert order == [
        ("POST", "/oauth/token"),
        ("GET", SESSIONS),
        ("POST", f"{SESSIONS}/{SESSION_UUID}/validate"),
        ("GET", f"/api/session/v1/authentications/{AUTH_ID}"),
        ("GET", f"/api/session/v1/authentications/{AUTH_ID}"),
        ("PATCH", f"{SESSIONS}/{SESSION_UUID}"),
        ("POST", "/oauth/token"),
    ]
    assert [s for s, _ in events] == ["requested", "pending", "approved"]
    assert events[0][1]["challenge_id"] == CHALLENGE_ID
    # Activation sends only the challenge id.
    patch = fake.requests[5]
    assert json.loads(patch.headers["x-once-authentication-info"]) == {"id": CHALLENGE_ID}
    # Banking token is in use and persisted in memory.
    assert client._access_token in fake.access_tokens
    assert client.get_token_expiry() is not None


async def test_request_info_header_format(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    await asyncio.gather(*(client.get_account_balances() for _ in range(20)))

    infos = [
        json.loads(r.headers["x-http-request-info"])["clientRequestId"]
        for r in fake.requests
        if "x-http-request-info" in r.headers
    ]
    session_ids = {i["sessionId"] for i in infos}
    assert len(session_ids) == 1
    (session_id,) = session_ids
    assert re.fullmatch(r"[0-9a-f]{32}", session_id)  # PDF §1.2.2: max 32 hex chars
    request_ids = [i["requestId"] for i in infos]
    assert all(re.fullmatch(r"[1-9][0-9]{8}", rid) for rid in request_ids)
    assert len(set(request_ids)) == len(request_ids)


async def test_invalid_credentials(fake: FakeComdirect, make_client) -> None:
    client = make_client(username="wrong")
    with pytest.raises(AuthenticationError, match="Invalid credentials"):
        await client.authenticate()
    assert not client.is_authenticated()
    assert len(fake.requests) == 1


async def test_unsupported_tan_type(fake: FakeComdirect, make_client) -> None:
    fake.tan_type = "M_TAN"
    fake.available_tan_types = ["M_TAN"]
    client = make_client()
    with pytest.raises(AuthenticationError, match="Unsupported TAN type"):
        await client.authenticate()


async def test_step3_requests_push_tan_explicitly(fake: FakeComdirect, make_client) -> None:
    """Without the request header the server would answer with the preferred
    method (the fake: photoTAN) and the login could not succeed."""
    assert fake.tan_type == "P_TAN"  # photoTAN preferred, push-TAN available
    client = make_client()
    await login(client)
    (validate,) = [r for r in fake.requests if r.url.path.endswith("/validate")]
    assert json.loads(validate.headers["x-once-authentication-info"]) == {"typ": "P_TAN_PUSH"}


async def test_other_tan_type_despite_push_request_fails_without_polling(
    fake: FakeComdirect, make_client
) -> None:
    fake.available_tan_types = ["P_TAN"]  # push-TAN not set up for this user
    events: list[str] = []
    client = make_client(tan_status_callback=lambda s, d: events.append(s))
    with pytest.raises(AuthenticationError) as exc:
        await client.authenticate()
    message = str(exc.value)
    assert "Unsupported TAN type P_TAN" in message
    assert "only push-TAN" in message
    assert "preferred TAN method in the comdirect app" in message
    assert fake.count("GET", f"/api/session/v1/authentications/{AUTH_ID}") == 0
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0
    assert events == []  # nothing to approve: no "requested"
    assert not client.is_authenticated()


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.example.com/api/session/v1/authentications/X",
        "//evil.example.com/api/session/v1/authentications/X",
        "http://api.comdirect.de/api/session/v1/authentications/X",
        "api/session/v1/authentications/X",
        "/api/session/v1/authentications/../../../oauth/token",
    ],
)
async def test_poll_link_must_be_same_origin(fake: FakeComdirect, make_client, href: str) -> None:
    fake.poll_href = href
    client = make_client()
    with pytest.raises(AuthenticationError):
        await client.authenticate()
    assert all(r.url.host == "api.comdirect.de" for r in fake.requests)
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0


async def test_poll_link_absolute_same_origin_is_accepted(fake: FakeComdirect, make_client) -> None:
    fake.poll_href = f"https://API.comdirect.de:443/api/session/v1/authentications/{AUTH_ID}"
    client = make_client()
    await login(client)


async def test_tan_timeout(fake: FakeComdirect, make_client) -> None:
    fake.tan_statuses = ["PENDING"]
    events: list[str] = []
    client = make_client(
        tan_timeout_seconds=0.1,
        tan_poll_interval_seconds=0.02,
        tan_status_callback=lambda s, d: events.append(s),
    )
    with pytest.raises(TANTimeoutError):
        await client.authenticate()
    assert events[-1] == "timeout"
    assert not client.is_authenticated()
    # Exactly one challenge — no automatic TAN retries.
    assert fake.count("POST", f"{SESSIONS}/{SESSION_UUID}/validate") == 1


async def test_poll_transient_errors_are_retried(fake: FakeComdirect, make_client) -> None:
    poll = f"GET /api/session/v1/authentications/{AUTH_ID}"
    fake.push(
        poll,
        httpx.Response(503),
        httpx.ConnectError("boom"),
        json_response(429, {}, headers={"Retry-After": "0"}),
    )
    client = make_client()
    await login(client)


async def test_poll_429_honours_retry_after(fake: FakeComdirect, make_client, monkeypatch) -> None:
    poll = f"GET /api/session/v1/authentications/{AUTH_ID}"
    fake.push(poll, json_response(429, {}, headers={"Retry-After": "0.3"}))
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("comdirect_client.auth_flow._sleep", recording_sleep)
    client = make_client()
    await login(client)
    assert any(abs(s - 0.3) < 1e-6 for s in sleeps)


@pytest.mark.parametrize("status", [401, 403, 404, 422])
async def test_poll_non_transient_status_aborts(fake: FakeComdirect, make_client, status) -> None:
    fake.push(f"GET /api/session/v1/authentications/{AUTH_ID}", json_response(status, {}))
    client = make_client()
    with pytest.raises(AuthenticationError):
        await client.authenticate()
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0


async def test_poll_unknown_status_aborts(fake: FakeComdirect, make_client) -> None:
    fake.tan_statuses = ["REJECTED"]
    client = make_client()
    with pytest.raises(AuthenticationError, match="Unexpected TAN status"):
        await client.authenticate()


async def test_poll_request_timeout_is_capped_by_tan_deadline(
    fake: FakeComdirect, make_client
) -> None:
    fake.tan_statuses = ["PENDING"]
    client = make_client(timeout_seconds=30, tan_timeout_seconds=0.3, tan_poll_interval_seconds=0.1)
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(TANTimeoutError):
        await client.authenticate()
    assert loop.time() - start < 0.3 + 0.25
    polls = [r for r in fake.requests if r.url.path.endswith(AUTH_ID)]
    assert polls
    for r in polls:
        # No minimum request timeout beyond the TAN deadline.
        assert 0 < r.extensions["timeout"]["read"] <= 0.3


async def test_hanging_poll_cannot_pass_the_tan_deadline(fake: FakeComdirect, make_client) -> None:
    """The deadline is enforced by us, not by the transport's timeout."""

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    fake.push(f"GET /api/session/v1/authentications/{AUTH_ID}", hang)
    client = make_client(
        timeout_seconds=30, tan_timeout_seconds=0.2, tan_poll_interval_seconds=0.05
    )
    with pytest.raises(TANTimeoutError):
        await asyncio.wait_for(client.authenticate(), 2)
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0


async def test_approval_arriving_after_the_deadline_is_not_accepted(
    fake: FakeComdirect, make_client
) -> None:
    async def slow_approval(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.035)
        return json_response(200, {"status": "AUTHENTICATED"})

    fake.push(f"GET /api/session/v1/authentications/{AUTH_ID}", slow_approval)
    client = make_client(tan_timeout_seconds=0.02, tan_poll_interval_seconds=0.005)
    with pytest.raises(TANTimeoutError):
        await client.authenticate()
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0
    assert not client.is_authenticated()


@pytest.mark.parametrize(
    "expires_in", [10**14, 86_401, "1e30", 1.5, 2**63], ids=["huge", "day+1", "str", "float", "i64"]
)
async def test_login_rejects_out_of_range_expires_in(
    fake: FakeComdirect, make_client, expires_in
) -> None:
    def secondary(request: httpx.Request) -> httpx.Response:
        body = fake.issue_banking_tokens()
        body["expires_in"] = expires_in
        return json_response(200, body)

    fake.push("secondary", secondary)
    client = make_client()
    with pytest.raises(AuthenticationError, match="expires_in"):
        await client.authenticate()
    assert not client.is_authenticated()


async def test_out_of_range_expires_in_on_refresh_is_never_applied(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    old = (client._access_token, client._refresh_token, client._token_expiry)

    def refresh(request: httpx.Request) -> httpx.Response:
        body = fake.issue_banking_tokens()
        body["expires_in"] = 10**14
        return json_response(200, body)

    fake.push("refresh", refresh, refresh, refresh)  # every retry gets the same answer
    assert await client.refresh_token() is False
    assert (client._access_token, client._refresh_token, client._token_expiry) == old


@pytest.mark.parametrize(
    ("response", "match"),
    [
        (json_response(200, {"identifier": "OTHER", "sessionTanActive": True}), "session"),
        (json_response(200, {"identifier": SESSION_UUID, "sessionTanActive": False}), "active"),
        (json_response(200, ["x"]), "session"),
        (httpx.Response(200, text="ok", headers={"content-type": "text/plain"}), "JSON"),
    ],
)
async def test_activation_response_is_validated(
    fake: FakeComdirect, make_client, response, match
) -> None:
    fake.push(f"PATCH {SESSIONS}/{SESSION_UUID}", response)
    client = make_client()
    with pytest.raises(SessionActivationError, match=match):
        await client.authenticate()
    assert fake.count("POST", "/oauth/token", grant="cd_secondary") == 0


async def test_challenge_response_for_other_session_is_rejected(
    fake: FakeComdirect, make_client
) -> None:
    info = {"id": CHALLENGE_ID, "typ": "P_TAN_PUSH", "link": {"href": fake.poll_href}}
    fake.push(
        f"POST {SESSIONS}/{SESSION_UUID}/validate",
        json_response(
            201, {"identifier": "OTHER"}, {"x-once-authentication-info": json.dumps(info)}
        ),
    )
    client = make_client()
    with pytest.raises(AuthenticationError, match="session"):
        await client.authenticate()
    assert fake.count("GET", f"/api/session/v1/authentications/{AUTH_ID}") == 0


@pytest.mark.parametrize(
    ("key", "response", "match"),
    [
        ("secondary", json_response(200, {"access_token": "a", "expires_in": 599}), "token_type"),
        (
            "secondary",
            json_response(200, {"access_token": "a", "token_type": "bearer", "expires_in": 9}),
            "refresh_token missing",
        ),
        (
            "secondary",
            json_response(
                200,
                {"access_token": "", "refresh_token": "r", "token_type": "bearer", "expires_in": 9},
            ),
            "access_token",
        ),
        (
            "secondary",
            json_response(
                200,
                {
                    "access_token": "a",
                    "refresh_token": "r",
                    "token_type": "bearer",
                    "expires_in": 0,
                },
            ),
            "expires_in",
        ),
        (
            "secondary",
            json_response(
                200,
                {"access_token": "a", "refresh_token": "r", "token_type": "mac", "expires_in": 9},
            ),
            "token_type",
        ),
        (
            "secondary",
            httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
            "JSON",
        ),
        ("secondary", json_response(200, ["not", "an", "object"]), "not a JSON object"),
        ("password", httpx.Response(302, headers={"location": "https://evil.example"}), "302"),
        ("password", json_response(200, {"token_type": "bearer", "expires_in": 9}), "access_token"),
    ],
)
async def test_token_responses_are_validated(
    fake: FakeComdirect, make_client, key, response, match
) -> None:
    fake.push(key, response)
    client = make_client()
    with pytest.raises(AuthenticationError, match=match):
        await client.authenticate()
    assert not client.is_authenticated()


async def test_password_grant_server_errors_are_typed(fake: FakeComdirect, make_client) -> None:
    fake.push("password", json_response(503, {}), json_response(429, {}, {"Retry-After": "7"}))
    client = make_client()
    with pytest.raises(ServerError):
        await client.authenticate()
    with pytest.raises(RateLimitError) as exc:
        await client.authenticate()
    assert exc.value.retry_after == 7


@pytest.mark.parametrize(
    ("key", "response", "match"),
    [
        (f"GET {SESSIONS}", json_response(200, []), "No session data"),
        (f"GET {SESSIONS}", json_response(200, [{"foo": 1}]), "identifier"),
        (f"GET {SESSIONS}", json_response(403, {}), "403"),
        (
            f"GET {SESSIONS}",
            httpx.Response(200, text="x", headers={"content-type": "text/plain"}),
            "JSON",
        ),
        (f"POST {SESSIONS}/{SESSION_UUID}/validate", json_response(201, OWN), "Missing x-once"),
        (
            f"POST {SESSIONS}/{SESSION_UUID}/validate",
            json_response(201, OWN, {"x-once-authentication-info": "{broken"}),
            "not valid JSON",
        ),
        (
            f"POST {SESSIONS}/{SESSION_UUID}/validate",
            json_response(201, OWN, {"x-once-authentication-info": "[1]"}),
            "not a JSON object",
        ),
        (
            f"POST {SESSIONS}/{SESSION_UUID}/validate",
            json_response(201, OWN, {"x-once-authentication-info": '{"typ": "P_TAN_PUSH"}'}),
            "missing 'id'",
        ),
        (
            f"POST {SESSIONS}/{SESSION_UUID}/validate",
            json_response(
                201, OWN, {"x-once-authentication-info": '{"id": "1", "typ": "P_TAN_PUSH"}'}
            ),
            "no polling link",
        ),
        (
            f"POST {SESSIONS}/{SESSION_UUID}/validate",
            json_response(
                422,
                {"messages": [{"severity": "ERROR", "key": "tan.locked", "message": "x"}]},
            ),
            "tan.locked",
        ),
        (
            f"GET /api/session/v1/authentications/{AUTH_ID}",
            json_response(200, {"nostatus": True}),
            "no status",
        ),
    ],
)
async def test_session_steps_are_validated(
    fake: FakeComdirect, make_client, key, response, match
) -> None:
    fake.push(key, response)
    client = make_client()
    with pytest.raises(AuthenticationError, match=match):
        await client.authenticate()


async def test_activation_failure(fake: FakeComdirect, make_client) -> None:
    fake.push(f"PATCH {SESSIONS}/{SESSION_UUID}", json_response(422, {}))
    client = make_client()
    with pytest.raises(SessionActivationError):
        await client.authenticate()


async def test_concurrent_authenticate_is_single_flight(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await asyncio.gather(*(client.authenticate() for _ in range(5)))
    assert fake.count("POST", "/oauth/token", grant="password") == 1
    assert fake.count("POST", f"{SESSIONS}/{SESSION_UUID}/validate") == 1
    assert fake.count("POST", "/oauth/token", grant="cd_secondary") == 1
    # A later call starts a new login.
    await client.authenticate()
    assert fake.count("POST", "/oauth/token", grant="password") == 2


async def test_concurrent_authenticate_shares_failure(fake: FakeComdirect, make_client) -> None:
    client = make_client(username="wrong")
    results = await asyncio.gather(
        *(client.authenticate() for _ in range(3)), return_exceptions=True
    )
    assert all(isinstance(r, AuthenticationError) for r in results)
    assert fake.count("POST", "/oauth/token", grant="password") == 1


async def test_failed_login_keeps_existing_tokens(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    token = client._access_token
    fake.tan_statuses = ["PENDING"]
    client.tan_timeout_seconds = 0.05
    with pytest.raises(TANTimeoutError):
        await client.authenticate()
    assert client._access_token == token
    await client.get_account_balances()


async def test_cancelled_waiter_does_not_abort_login(fake: FakeComdirect, make_client) -> None:
    fake.tan_statuses = ["PENDING"] * 5 + ["AUTHENTICATED"]
    client = make_client()
    waiter = asyncio.ensure_future(client.authenticate())
    await asyncio.sleep(0.02)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await client.authenticate()  # joins the still running login
    assert fake.count("POST", "/oauth/token", grant="password") == 1
    assert client.is_authenticated()


async def test_tan_callback_errors_are_swallowed(fake: FakeComdirect, make_client, caplog) -> None:
    def broken(status: str, data: dict) -> None:
        raise RuntimeError("callback bug")

    client = make_client(tan_status_callback=broken)
    await login(client)
    assert "Error in TAN status callback" in caplog.text


async def test_async_tan_callback_is_awaited(fake: FakeComdirect, make_client) -> None:
    events: list[str] = []

    async def notify(status: str, data: dict) -> None:
        await asyncio.sleep(0)
        events.append(status)

    client = make_client(tan_status_callback=notify)
    await login(client)
    assert events == ["requested", "pending", "approved"]


async def test_async_tan_callback_errors_are_swallowed(
    fake: FakeComdirect, make_client, caplog
) -> None:
    async def broken(status: str, data: dict) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("callback bug")

    client = make_client(tan_status_callback=broken)
    await login(client)
    assert "Error in TAN status callback" in caplog.text
    assert "never awaited" not in caplog.text


async def test_progress_callback_every_ten_seconds(
    fake: FakeComdirect, make_client, monkeypatch
) -> None:
    """Fake a slow approval with a virtual clock: progress events at 10s steps."""
    clock = [0.0]
    monkeypatch.setattr("comdirect_client.auth_flow._monotonic", lambda: clock[0])

    async def fake_sleep(delay: float) -> None:
        clock[0] += delay

    monkeypatch.setattr("comdirect_client.auth_flow._sleep", fake_sleep)
    fake.tan_statuses = ["PENDING"] * 25 + ["AUTHENTICATED"]
    events: list[tuple[str, dict]] = []
    client = make_client(
        tan_timeout_seconds=60,
        tan_poll_interval_seconds=1.0,
        tan_status_callback=lambda s, d: events.append((s, d)),
    )
    await login(client)
    pending = [d for s, d in events if s == "pending"]
    assert [d["elapsed_seconds"] for d in pending] == [0, 10, 20]
    assert pending[1]["remaining_seconds"] == 50


def test_auth_result_repr_hides_tokens() -> None:
    result = AuthResult(access_token="secret-a", refresh_token="secret-r", expires_in=1)
    assert "secret" not in repr(result)


async def test_no_secrets_in_logs(fake: FakeComdirect, make_client, log_capture) -> None:
    client = make_client()
    await login(client)
    await client.get_transactions(client_account_id())
    # httpx logs full request URLs itself (README: silence the "httpx"
    # logger); this test covers the library's own log records.
    text = "\n".join(
        r.getMessage() for r in log_capture.records if r.name.startswith("comdirect_client")
    )
    for secret in [PASSWORD, "test-client-secret-XYZ", client._access_token, client._refresh_token]:
        assert secret not in text
    assert CHALLENGE_ID not in text
    assert client_account_id() not in text


def client_account_id() -> str:
    from conftest import ACCOUNT_ID

    return ACCOUNT_ID


FOREIGN = "Kontonummer DE00 9999 leaked"


@pytest.mark.parametrize(
    ("key", "response"),
    [
        ("password", json_response(400, {"error": FOREIGN})),
        ("secondary", json_response(403, {"error": FOREIGN})),
        ("secondary", json_response(200, {"access_token": "a", "token_type": FOREIGN})),
        (
            f"GET /api/session/v1/authentications/{AUTH_ID}",
            json_response(200, {"status": FOREIGN}),
        ),
        (
            f"GET {SESSIONS}",
            httpx.Response(200, text="x", headers={"content-type": f"text/{FOREIGN}"}),
        ),
    ],
)
async def test_foreign_values_are_not_echoed_in_errors(
    fake: FakeComdirect, make_client, key, response
) -> None:
    fake.push(key, response)
    client = make_client()
    with pytest.raises(AuthenticationError) as exc:
        await client.authenticate()
    assert FOREIGN not in str(exc.value)
    assert "DE00" not in repr(exc.value)


async def test_foreign_tan_type_is_not_echoed(fake: FakeComdirect, make_client) -> None:
    fake.tan_type = FOREIGN
    fake.available_tan_types = [FOREIGN]
    client = make_client()
    with pytest.raises(AuthenticationError, match="Unsupported TAN type") as exc:
        await client.authenticate()
    assert FOREIGN not in str(exc.value)


async def test_approval_after_a_blocked_event_loop_is_not_accepted(
    fake: FakeComdirect, make_client
) -> None:
    """A poll that blocks the event loop past the deadline cannot be
    cancelled by the timeout; its answer must still be rejected."""
    import time

    def blocking_approval(request: httpx.Request) -> httpx.Response:
        time.sleep(0.035)
        return json_response(200, {"status": "AUTHENTICATED"})

    fake.push(f"GET /api/session/v1/authentications/{AUTH_ID}", blocking_approval)
    client = make_client(tan_timeout_seconds=0.02, tan_poll_interval_seconds=0.005)
    with pytest.raises(TANTimeoutError):
        await client.authenticate()
    assert fake.count("PATCH", f"{SESSIONS}/{SESSION_UUID}") == 0
