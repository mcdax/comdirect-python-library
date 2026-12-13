"""Public interface: 0.1.0 compatibility, constructor validation, base URL rules."""

import inspect
import math
import re
from datetime import UTC

import pytest

import comdirect_client
from comdirect_client import ComdirectClient, TokenPersistence
from comdirect_client.exceptions import (
    AccountNotFoundError,
    AuthenticationError,
    ClientClosedError,
    ComdirectAPIError,
    NetworkTimeoutError,
    NotFoundError,
    RateLimitError,
    RefreshOutcomeUnknownError,
    ResponseFormatError,
    ServerError,
    SessionActivationError,
    TANTimeoutError,
    TokenExpiredError,
    TokenStorageError,
    TransportError,
    ValidationError,
)
from comdirect_client.http_api import (
    api_origin,
    normalize_base_url,
    parse_retry_after,
    resolve_server_link,
)

# Positional parameter order of the published 0.1.0 wheel (the contract).
V010_POSITIONAL = {
    "__init__": [
        "client_id",
        "client_secret",
        "username",
        "password",
        "base_url",
        "reauth_callback",
        "token_refresh_threshold_seconds",
        "timeout_seconds",
        "token_storage_path",
    ],
    "get_account_balances": ["with_attributes", "without_attributes"],
    "get_transactions": [
        "account_id",
        "transaction_state",
        "transaction_direction",
        "paging_first",
        "with_attributes",
        "without_attributes",
    ],
    "authenticate": [],
    "refresh_token": [],
    "close": [],
}
V010_EXPORTS = {
    "ComdirectClient",
    "ComdirectAPIError",
    "AuthenticationError",
    "TANTimeoutError",
    "SessionActivationError",
    "TokenExpiredError",
    "NetworkTimeoutError",
    "AccountNotFoundError",
    "ValidationError",
    "ServerError",
    "TokenPersistence",
    "TokenStorageError",
    "AccountBalance",
    "Account",
    "Transaction",
    "AmountValue",
    "EnumText",
    "AccountInformation",
}


@pytest.mark.parametrize("method", sorted(V010_POSITIONAL))
def test_positional_parameters_match_0_1_0(method: str) -> None:
    sig = inspect.signature(getattr(ComdirectClient, method))
    positional = [
        p.name
        for p in sig.parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.name != "self"
    ]
    assert positional == V010_POSITIONAL[method]


def test_token_persistence_signature_is_compatible() -> None:
    sig = inspect.signature(TokenPersistence.__init__)
    positional = [p.name for p in sig.parameters.values() if p.kind == p.POSITIONAL_OR_KEYWORD]
    assert positional == ["self", "storage_path"]
    save = inspect.signature(TokenPersistence.save_tokens)
    assert [p.name for p in save.parameters.values() if p.kind == p.POSITIONAL_OR_KEYWORD] == [
        "self",
        "access_token",
        "refresh_token",
        "token_expiry",
    ]


def test_0_1_0_exports_still_exist() -> None:
    assert V010_EXPORTS <= set(comdirect_client.__all__)
    for name in comdirect_client.__all__:
        assert hasattr(comdirect_client, name)


def test_version_comes_from_metadata() -> None:
    from importlib.metadata import version

    assert comdirect_client.__version__ == version("comdirect-client")
    assert re.fullmatch(r"\d+\.\d+\.\d+.*", comdirect_client.__version__)


def test_constructor_positional_0_1_0_call(tmp_path) -> None:
    def cb(reason: str) -> None:
        pass

    client = ComdirectClient(
        "id",
        "secret",
        "user",
        "pw",
        "https://api.comdirect.de/",
        cb,
        60,
        10.0,
        str(tmp_path / "t.json"),
    )
    assert client.reauth_callback is cb
    assert client.token_refresh_threshold == 60
    assert client.timeout_seconds == 10.0
    assert client._token_storage.storage_path == tmp_path / "t.json"
    client._token_storage.release_lock()


def test_new_constructor_parameters_are_keyword_only() -> None:
    with pytest.raises(TypeError):
        ComdirectClient(  # type: ignore[misc]
            "id", "secret", "user", "pw", "https://api.comdirect.de", None, 120, 30.0, None, None
        )


def test_defaults_and_repr() -> None:
    client = ComdirectClient("id", "client-secret-value", "user", "password-value")
    assert client.base_url == "https://api.comdirect.de"
    assert not client.is_authenticated()
    assert client.get_token_expiry() is None
    text = repr(client)
    assert "client-secret-value" not in text and "password-value" not in text
    assert re.fullmatch(r"[0-9a-f]{32}", client._session_id)


def test_register_callbacks() -> None:
    client = ComdirectClient("id", "secret", "user", "pw")

    def reauth(reason: str) -> None:
        pass

    def tan(status: str, data: dict) -> None:
        pass

    client.register_reauth_callback(reauth)
    client.register_tan_status_callback(tan)
    assert client.reauth_callback is reauth
    assert client.tan_status_callback is tan


@pytest.mark.parametrize(
    "kwargs",
    [
        {"token_refresh_threshold_seconds": 0},
        {"token_refresh_threshold_seconds": -5},
        {"token_refresh_threshold_seconds": 4000},
        {"token_refresh_threshold_seconds": True},
        {"token_refresh_threshold_seconds": math.nan},
        {"token_refresh_threshold_seconds": "120"},
        {"timeout_seconds": 0},
        {"timeout_seconds": math.inf},
        {"tan_timeout_seconds": 0},
        {"tan_poll_interval_seconds": 0},
        {"tan_poll_interval_seconds": 5, "tan_timeout_seconds": 2},
        # Equal interval and timeout would leave no time for a single poll.
        {"tan_poll_interval_seconds": 2, "tan_timeout_seconds": 2},
    ],
)
def test_invalid_timing_parameters(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        ComdirectClient("id", "secret", "user", "pw", **kwargs)


def test_fast_poll_interval_warns(caplog) -> None:
    ComdirectClient("id", "secret", "user", "pw", tan_poll_interval_seconds=0.5)
    assert "rate limiting" in caplog.text


# ---------------------------------------------------------------------------
# Base URL / links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("https://api.comdirect.de", "https://api.comdirect.de"),
        ("https://api.comdirect.de/", "https://api.comdirect.de"),
        ("HTTPS://API.Comdirect.DE:443/", "https://api.comdirect.de"),
        ("https://proxy.local:8443/comdirect/", "https://proxy.local:8443/comdirect"),
        ("https://[::1]:8443", "https://[::1]:8443"),
    ],
)
def test_normalize_base_url(raw: str, normalized: str) -> None:
    assert normalize_base_url(raw) == normalized


@pytest.mark.parametrize(
    "raw",
    [
        "http://api.comdirect.de",
        "ftp://api.comdirect.de",
        "https://user:pw@api.comdirect.de",
        "https://api.comdirect.de?x=1",
        "https://api.comdirect.de#frag",
        "https://",
        "",
        "https://api.comdirect.de:99999",
    ],
)
def test_rejected_base_urls(raw: str) -> None:
    with pytest.raises(ValueError):
        ComdirectClient("id", "secret", "user", "pw", base_url=raw)


def test_insecure_http_requires_opt_in() -> None:
    client = ComdirectClient(
        "id", "secret", "user", "pw", base_url="http://localhost:8080/", allow_insecure_http=True
    )
    assert client.base_url == "http://localhost:8080"
    assert normalize_base_url("http://localhost:80", allow_insecure_http=True) == "http://localhost"


def test_api_origin() -> None:
    assert api_origin("https://proxy.local:8443/comdirect") == "https://proxy.local:8443"


def test_resolve_server_link_keeps_query() -> None:
    assert (
        resolve_server_link("https://api.comdirect.de", "/api/x?a=1")
        == "https://api.comdirect.de/api/x?a=1"
    )


@pytest.mark.parametrize("href", ["", "https://", "https://api.comdirect.de:bad/x"])
def test_resolve_server_link_rejects_garbage(href: str) -> None:
    with pytest.raises(AuthenticationError):
        resolve_server_link("https://api.comdirect.de", href)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("5", 5.0), ("-3", 0.0), ("nan", None), ("garbage", None)],
)
def test_parse_retry_after(value, expected) -> None:
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date_in_future() -> None:
    from datetime import datetime

    now = datetime(2015, 10, 21, 7, 27, 0, tzinfo=UTC)
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=now) == 60


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        AuthenticationError,
        TANTimeoutError,
        SessionActivationError,
        TokenExpiredError,
        TransportError,
        NetworkTimeoutError,
        RateLimitError,
        ResponseFormatError,
        NotFoundError,
        AccountNotFoundError,
        ValidationError,
        ServerError,
        TokenStorageError,
        RefreshOutcomeUnknownError,
        ClientClosedError,
    ],
)
def test_exception_hierarchy(exc: type) -> None:
    assert issubclass(exc, ComdirectAPIError)


def test_every_exported_exception_is_documented_in_the_hierarchy() -> None:
    from comdirect_client import exceptions

    exported = {
        name
        for name in comdirect_client.__all__
        if isinstance(getattr(comdirect_client, name), type)
        and issubclass(getattr(comdirect_client, name), ComdirectAPIError)
    }
    assert {"RefreshOutcomeUnknownError", "ClientClosedError"} <= exported
    for name in exported:
        assert name in (exceptions.__doc__ or ""), name


def test_specific_subclasses() -> None:
    assert issubclass(NetworkTimeoutError, TransportError)
    assert issubclass(AccountNotFoundError, NotFoundError)
    err = RateLimitError("x", retry_after=3)
    assert err.retry_after == 3 and err.status_code == 429
    assert ComdirectAPIError().message_keys == []
