"""Small edge cases of validation helpers, httpx error mapping and refresh guards."""

import httpx
import pytest
from conftest import AUTH_ID, FakeComdirect, json_response, login, settle_callbacks
from test_lifecycle import expire_now, refreshes

from comdirect_client import (
    AuthenticationError,
    RefreshOutcomeUnknownError,
    ResponseFormatError,
    TokenExpiredError,
    TokenStorageError,
    TransportError,
)
from comdirect_client._redact import mask
from comdirect_client.http_api import oauth_error_code, parse_token_response
from comdirect_client.models import AmountValue
from comdirect_client.token_storage import TokenPersistence


def token_response(body: object) -> httpx.Response:
    return httpx.Response(200, json=body)


BASE = {"access_token": "a", "token_type": "bearer", "refresh_token": "r", "expires_in": 599}


@pytest.mark.parametrize(
    ("patch", "match"),
    [
        ({"refresh_token": " "}, "refresh_token"),
        ({"refresh_token": 5}, "refresh_token"),
        ({"expires_in": "9" * 13}, "expires_in"),
        ({"expires_in": True}, "expires_in"),
        ({"expires_in": -1}, "expires_in"),
    ],
)
def test_token_response_edge_cases(patch: dict, match: str) -> None:
    with pytest.raises(AuthenticationError, match=match):
        parse_token_response(
            token_response({**BASE, **patch}), what="t", require_refresh_token=True
        )


def test_token_response_accepts_digit_string_expires_in() -> None:
    parsed = parse_token_response(
        token_response({**BASE, "expires_in": "599"}), what="t", require_refresh_token=True
    )
    assert parsed.expires_in == 599


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"error": "invalid_grant"}, "invalid_grant"),
        ({"error": "made up text"}, "other"),
        ({"error": ""}, None),
        ({"no": "error"}, None),
        (["x"], None),
    ],
)
def test_oauth_error_code(body: object, expected: object) -> None:
    assert oauth_error_code(httpx.Response(400, json=body)) == expected
    assert oauth_error_code(httpx.Response(400, text="not json")) is None


@pytest.mark.parametrize(
    "data",
    [
        {"value": ["1"], "unit": "EUR"},
        {"value": True, "unit": "EUR"},
        {"value": "1", "unit": 978},
        {"value": "Infinity", "unit": "EUR"},
    ],
)
def test_amount_value_rejects_bad_shapes(data: dict) -> None:
    with pytest.raises((TypeError, ValueError)):
        AmountValue.from_dict(data)


def test_amount_value_accepts_numbers() -> None:
    assert str(AmountValue.from_dict({"value": 1.1, "unit": "EUR"}).value) == "1.1"
    assert str(AmountValue.from_dict({"value": 3, "unit": "EUR"}).value) == "3"


def test_mask_none() -> None:
    assert mask(None) == "<none>"


@pytest.mark.parametrize("make_path", [lambda tmp: str(tmp / ".."), lambda tmp: ""])
def test_token_path_must_name_a_file(tmp_path, make_path) -> None:
    with pytest.raises(TokenStorageError, match="name a file"):
        TokenPersistence(make_path(tmp_path))


async def test_poll_non_json_answer_aborts_login(fake: FakeComdirect, make_client) -> None:
    fake.push(
        f"GET /api/session/v1/authentications/{AUTH_ID}",
        httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
    )
    client = make_client()
    with pytest.raises(AuthenticationError, match="JSON"):
        await client.authenticate()


async def test_refresh_guards(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    generation = client._token_generation
    # Fresh token, not forced: nothing to do.
    await client._refresh(generation)
    # Tokens replaced (here: dropped) since the caller looked.
    client._drop_tokens()
    with pytest.raises(TokenExpiredError, match="Not authenticated"):
        await client._refresh(generation)
    await login(client)
    client._refresh_token = None
    with pytest.raises(TokenExpiredError, match="No refresh token"):
        await client._refresh(client._token_generation, force=True)
    assert fake.count("POST", "/oauth/token", grant="refresh_token") == 0


async def test_get_order_requires_an_object(fake: FakeComdirect, make_client) -> None:
    client = make_client()
    await login(client)
    fake.push("GET /api/brokerage/v3/orders/ORDER1", json_response(200, ["x"]))
    with pytest.raises(ResponseFormatError):
        await client.get_order("ORDER1")


# ---------------------------------------------------------------------------
# httpx errors outside TransportError, refresh classification
# ---------------------------------------------------------------------------

BALANCES = "GET /api/banking/clients/user/v2/accounts/balances"


class _BrokenGzip(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"this is not gzip"


def broken_gzip(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-encoding": "gzip", "content-type": "application/json"},
        stream=_BrokenGzip(),
    )


async def test_undecodable_refresh_answer_is_an_unknown_outcome(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    await client._stop_refresh_task()
    old_refresh = client._refresh_token
    fake.push("refresh", broken_gzip)
    expire_now(client)
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    assert refreshes(fake) == 1
    assert client._refresh_token == old_refresh


async def test_undecodable_api_answer_is_a_response_format_error(
    fake: FakeComdirect, make_client
) -> None:
    client = make_client()
    await login(client)
    fake.push(BALANCES, broken_gzip)
    with pytest.raises(ResponseFormatError):
        await client.get_account_balances()


@pytest.mark.parametrize(
    "error",
    [httpx.TooManyRedirects("r"), httpx.RequestError("r"), httpx.StreamConsumed()],
    ids=["too-many-redirects", "request-error", "stream-error"],
)
async def test_other_httpx_errors_are_mapped(fake: FakeComdirect, make_client, error) -> None:
    client = make_client()
    await login(client)
    fake.push(BALANCES, error)
    with pytest.raises(TransportError) as exc:
        await client.get_account_balances()
    assert exc.value.request_sent is True


# ---------------------------------------------------------------------------
# Refresh classification and backoff
# ---------------------------------------------------------------------------


async def test_400_invalid_token_on_refresh_drops_tokens(fake: FakeComdirect, make_client) -> None:
    reasons: list[str] = []
    client = make_client(reauth_callback=reasons.append)
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", json_response(400, {"error": "invalid_token"}))
    with pytest.raises(TokenExpiredError):
        await client._refresh(client._token_generation, force=True)
    assert not client.is_authenticated()
    await settle_callbacks(client)
    assert reasons == ["token_refresh_failed"]
