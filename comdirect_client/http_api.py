"""Low-level HTTP layer for the comdirect REST API.

Everything that touches the wire goes through :func:`send`, which maps
transport failures to library exceptions. Responses are checked against an
explicit set of expected status codes (:func:`raise_for_status`) and parsed
with shape validation (:func:`parse_json`, :func:`values_and_paging`), so a
redirect, an HTML error page or a JSON error body never leaks through as a
"successful" result.

This module is stateless apart from the small :class:`ApiContext` value that
bundles the HTTP client, the validated base URL and the per-session request
id generator. Token refresh, retries after ``401`` and background tasks live
in :mod:`comdirect_client.client`.
"""

import email.utils
import json
import logging
import re
import secrets
import threading
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from comdirect_client.exceptions import (
    AuthenticationError,
    BusinessMessage,
    ComdirectAPIError,
    NetworkTimeoutError,
    NotFoundError,
    RateLimitError,
    ResponseFormatError,
    ServerError,
    SessionActivationError,
    TokenExpiredError,
    TransportError,
    ValidationError,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.comdirect.de"

_DEFAULT_PORTS = {"https": 443, "http": 80}


# ---------------------------------------------------------------------------
# Base URL / link validation
# ---------------------------------------------------------------------------


def normalize_base_url(base_url: str, *, allow_insecure_http: bool = False) -> str:
    """Validate ``base_url`` and return it without a trailing slash.

    Only ``https`` is accepted unless ``allow_insecure_http=True`` (meant for
    local test servers). User info, query strings and fragments are rejected
    because they would silently be dropped or leak credentials.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url must be a non-empty string")
    parts = urllib.parse.urlsplit(base_url.strip())
    scheme = parts.scheme.lower()
    if scheme == "http":
        if not allow_insecure_http:
            raise ValueError(
                "base_url must use https; pass allow_insecure_http=True only for local tests"
            )
    elif scheme != "https":
        raise ValueError(f"base_url must use https, got scheme {parts.scheme!r}")
    if not parts.hostname:
        raise ValueError("base_url has no host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not contain user info")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not contain a query string or fragment")
    try:
        port = parts.port
    except ValueError as e:
        raise ValueError(f"base_url has an invalid port: {e}") from e
    host = parts.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    path = parts.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def api_origin(base_url: str) -> str:
    """Return ``scheme://host[:port]`` of an already-normalized base URL."""
    parts = urllib.parse.urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def build_url(base_url: str, path: str) -> str:
    """Join ``base_url`` and an absolute path (``/api/...``)."""
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(f"API path must start with a single '/': {path!r}")
    return f"{base_url}{path}"


def resolve_server_link(base_url: str, href: str) -> str:
    """Turn a server-supplied link (e.g. the push-TAN polling ``href``) into a URL.

    Accepts a path relative to the API origin (``/api/session/...``) or an
    absolute URL on the *same origin* as ``base_url``. Anything else (other
    hosts, scheme changes, protocol-relative ``//host`` links) is rejected so
    a manipulated response cannot redirect our bearer token elsewhere.
    """
    if not isinstance(href, str) or not href:
        raise AuthenticationError("Server link is empty")
    parts = urllib.parse.urlsplit(href)
    if parts.scheme or parts.netloc:
        try:
            candidate = normalize_base_url(
                urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", "")),
                allow_insecure_http=True,
            )
        except ValueError as e:
            raise AuthenticationError("Server link is not a valid URL") from e
        if candidate != api_origin(base_url):
            raise AuthenticationError("Server link points to a different origin; refusing")
        path = parts.path
    else:
        path = parts.path
        if not path.startswith("/") or path.startswith("//"):
            raise AuthenticationError("Server link must be an absolute path")
    if ".." in path.split("/"):
        raise AuthenticationError("Server link contains path traversal")
    query = f"?{parts.query}" if parts.query else ""
    return f"{api_origin(base_url)}{path}{query}"


def quote_segment(value: str) -> str:
    """Percent-encode a single path segment (IDs may not contain ``/``)."""
    if not isinstance(value, str) or not value:
        raise ValueError("ID path segment must be a non-empty string")
    quoted = urllib.parse.quote(value, safe="")
    if quoted in (".", ".."):
        raise ValueError("ID path segment must not be '.' or '..'")
    return quoted


# ---------------------------------------------------------------------------
# Request-info header
# ---------------------------------------------------------------------------


class RequestIdGenerator:
    """Hands out 9-digit request ids that are unique within one session.

    The PDF (§1.2.2) requires a 9-digit unsigned number that makes each
    request unique within the session. A random start plus a monotonically
    increasing counter guarantees that for 900 million requests, unlike the
    old "last 9 digits of the millisecond clock" scheme, which collided for
    requests started within the same millisecond.
    """

    _LOW = 100_000_000
    _SPAN = 900_000_000

    def __init__(self, start: int | None = None) -> None:
        self._offset = secrets.randbelow(self._SPAN) if start is None else start % self._SPAN
        self._lock = threading.Lock()

    def next(self) -> str:
        with self._lock:
            value = self._LOW + self._offset
            self._offset = (self._offset + 1) % self._SPAN
        return str(value)


@dataclass
class ApiContext:
    """Everything a request needs besides the endpoint-specific arguments."""

    http: httpx.AsyncClient
    base_url: str
    session_id: str
    request_ids: RequestIdGenerator = field(default_factory=RequestIdGenerator)

    def request_info_header(self) -> str:
        return json.dumps(
            {
                "clientRequestId": {
                    "sessionId": self.session_id,
                    "requestId": self.request_ids.next(),
                }
            }
        )

    def bearer_headers(self, access_token: str, accept: str = "application/json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "Accept": accept,
            "x-http-request-info": self.request_info_header(),
        }


# ---------------------------------------------------------------------------
# Sending and response checking
# ---------------------------------------------------------------------------

TimeoutArg = float | None


async def send(
    ctx: ApiContext,
    method: str,
    url: str,
    *,
    what: str,
    headers: dict[str, str],
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    json_body: Any | None = None,
    timeout: TimeoutArg = None,
) -> httpx.Response:
    """Send one request and map transport failures to library exceptions.

    Exception messages deliberately contain only the operation name and the
    httpx exception class — never the URL (account ids) or the body.

    Every ``httpx.HTTPError`` (and ``httpx.StreamError``) is mapped: an
    undecodable body (``DecodingError``, e.g. broken gzip) is a
    :class:`ResponseFormatError`; everything else a :class:`TransportError`,
    with ``request_sent=False`` only for connect errors/timeouts.
    """
    # Never follow redirects: a 3xx is not a success, and following it could
    # carry the bearer token to another location.
    kwargs: dict[str, Any] = {"headers": headers, "follow_redirects": False}
    if params:
        kwargs["params"] = params
    if data is not None:
        kwargs["data"] = data
    if json_body is not None:
        kwargs["json"] = json_body
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        return await ctx.http.request(method, url, **kwargs)
    except httpx.TimeoutException as e:
        sent = not isinstance(e, (httpx.ConnectTimeout, httpx.PoolTimeout))
        raise NetworkTimeoutError(
            f"{what} timed out ({type(e).__name__})", request_sent=sent
        ) from e
    except httpx.TransportError as e:
        sent = not isinstance(e, httpx.ConnectError)
        raise TransportError(f"{what} failed ({type(e).__name__})", request_sent=sent) from e
    except httpx.DecodingError as e:
        raise ResponseFormatError(f"{what}: undecodable response body") from e
    except (httpx.HTTPError, httpx.StreamError) as e:
        raise TransportError(f"{what} failed ({type(e).__name__})", request_sent=True) from e


def parse_business_messages(response: httpx.Response) -> list[BusinessMessage]:
    """Extract BusinessMessages from ``x-http-response-info`` and the body.

    Malformed data is ignored; this must never raise.
    """
    raw_messages: list[Any] = []
    header = response.headers.get("x-http-response-info")
    if header:
        for candidate in (header, urllib.parse.unquote(header)):
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
                raw_messages.extend(parsed["messages"])
            break
    if not raw_messages and "json" in response.headers.get("content-type", "").lower():
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("messages"), list):
            raw_messages.extend(body["messages"])
    result = []
    for item in raw_messages:
        msg = BusinessMessage.from_dict(item)
        if msg is not None:
            result.append(msg)
    return result


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse a ``Retry-After`` header (delta seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    if seconds != seconds:  # NaN
        return None
    return max(0.0, seconds)


def raise_for_status(
    response: httpx.Response,
    *,
    expected: frozenset[int],
    what: str,
    not_found: type[ComdirectAPIError] = NotFoundError,
    client_error: type[ComdirectAPIError] = ValidationError,
) -> None:
    """Raise a typed exception unless ``response.status_code`` is expected.

    * ``401`` → :class:`TokenExpiredError` (the client refreshes and retries)
    * ``404`` → ``not_found``
    * ``429`` → :class:`RateLimitError` with ``retry_after``
    * other ``4xx`` → ``client_error`` (``ValidationError`` by default)
    * ``5xx`` → :class:`ServerError`
    * anything else (``1xx``, unexpected ``2xx``, ``3xx``) →
      :class:`ResponseFormatError` — a redirect is never a success.
    """
    status = response.status_code
    if status in expected:
        return
    messages = parse_business_messages(response)
    if status == 401:
        raise TokenExpiredError(f"{what}: unauthorized (401)", status_code=401, messages=messages)
    if status == 404:
        raise not_found(f"{what}: not found (404)", status_code=404, messages=messages)
    if status == 429:
        raise RateLimitError(
            f"{what}: rate limited (429)",
            retry_after=parse_retry_after(response.headers.get("retry-after")),
            messages=messages,
        )
    if status >= 500:
        raise ServerError(
            f"API server returned {status} for {what}", status_code=status, messages=messages
        )
    if status == 422:
        raise client_error(
            f"Invalid request parameters for {what} (422)", status_code=status, messages=messages
        )
    if 400 <= status < 500:
        raise client_error(
            f"Unexpected {status} response for {what}", status_code=status, messages=messages
        )
    raise ResponseFormatError(
        f"Unexpected HTTP status {status} for {what}", status_code=status, messages=messages
    )


_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,40}/[a-z0-9*][a-z0-9.+*-]{0,60}$")


def media_type_of(response: httpx.Response) -> str:
    """Lower-cased media type of the response without parameters."""
    return str(response.headers.get("content-type", "")).split(";")[0].strip().lower()


def shown_media_type(media_type: str) -> str:
    """A media type that is safe to put into an exception message."""
    if not media_type:
        return "<none>"
    return media_type if _MEDIA_TYPE_RE.match(media_type) else "<unrecognised>"


def is_json_media_type(media_type: str) -> bool:
    """``application/json``, ``application/problem+json``, ``*/*+json`` ..."""
    return media_type in ("application/json", "text/json") or media_type.endswith("+json")


def parse_json(response: httpx.Response, *, what: str) -> Any:
    """Return the decoded JSON body or raise :class:`ResponseFormatError`."""
    content_type = response.headers.get("content-type", "")
    if content_type and "json" not in content_type.lower():
        raise ResponseFormatError(
            f"{what}: expected a JSON response, got content type "
            f"{shown_media_type(media_type_of(response))}",
            status_code=response.status_code,
        )
    try:
        return response.json()
    except ValueError as e:
        raise ResponseFormatError(
            f"{what}: response body is not valid JSON", status_code=response.status_code
        ) from e


def values_and_paging(data: Any, *, what: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate a ``{"paging": {...}, "values": [...]}`` list response."""
    if not isinstance(data, dict):
        raise ResponseFormatError(f"{what}: expected a JSON object")
    values = data.get("values")
    if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
        raise ResponseFormatError(f"{what}: 'values' is missing or not a list of objects")
    paging = data.get("paging")
    return values, paging if isinstance(paging, dict) else {}


# ---------------------------------------------------------------------------
# OAuth2 token endpoint
# ---------------------------------------------------------------------------

_FORM_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/x-www-form-urlencoded",
}
_OK = frozenset({200})

# comdirect issues tokens with expires_in=599. Anything outside 1 s .. 1 day is
# treated as a malformed response (and would overflow datetime arithmetic).
MAX_EXPIRES_IN = 86_400

# RFC 6749 §5.2 / RFC 6750 §3.1 error codes. Other values from the server are
# not echoed into exception messages.
_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "invalid_token",
        "insufficient_scope",
    }
)


@dataclass
class TokenResponse:
    """Validated subset of an OAuth2 token response."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    expires_in: int
    scope: str | None = None


def parse_token_response(
    response: httpx.Response,
    *,
    what: str,
    require_refresh_token: bool,
    error: type[ComdirectAPIError] = AuthenticationError,
) -> TokenResponse:
    """Validate a ``200`` token response: bearer type, non-empty tokens,
    positive ``expires_in``. Raises ``error`` on any violation."""
    try:
        data = parse_json(response, what=what)
    except ResponseFormatError as e:
        raise error(str(e), status_code=response.status_code) from e
    if not isinstance(data, dict):
        raise error(f"{what}: token response is not a JSON object")
    token_type = data.get("token_type")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise error(f"{what}: token_type is not 'bearer'")
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise error(f"{what}: access_token missing or empty")
    refresh_token = data.get("refresh_token")
    if refresh_token is not None and (
        not isinstance(refresh_token, str) or not refresh_token.strip()
    ):
        raise error(f"{what}: refresh_token is empty or not a string")
    if require_refresh_token and refresh_token is None:
        raise error(f"{what}: refresh_token missing")
    raw_expires = data.get("expires_in")
    if isinstance(raw_expires, str) and raw_expires.isascii() and raw_expires.isdigit():
        raw_expires = int(raw_expires) if len(raw_expires) <= 12 else None
    if isinstance(raw_expires, bool) or not isinstance(raw_expires, int):
        raise error(f"{what}: expires_in missing or not an integer")
    expires_in = raw_expires
    if not 0 < expires_in <= MAX_EXPIRES_IN:
        raise error(f"{what}: expires_in out of range (1..{MAX_EXPIRES_IN})")
    scope = data.get("scope")
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
        scope=scope if isinstance(scope, str) else None,
    )


def oauth_error_code(response: httpx.Response) -> str | None:
    """The RFC 6749 ``error`` code of an OAuth error body, or ``None``.

    Unknown codes are returned as ``"other"`` so foreign text never ends up
    in exception messages.
    """
    try:
        data = response.json()
    except ValueError:
        return None
    code = data.get("error") if isinstance(data, dict) else None
    if not isinstance(code, str) or not code:
        return None
    return code if code in _OAUTH_ERROR_CODES else "other"


_oauth_error_code = oauth_error_code


def _raise_for_auth_status(
    response: httpx.Response,
    *,
    what: str,
    error: type[ComdirectAPIError],
    expected: frozenset[int] = _OK,
) -> None:
    """Auth-flow variant of :func:`raise_for_status`: 4xx → ``error``,
    429 → RateLimitError, 5xx → ServerError, 3xx/unexpected → ``error``."""
    status = response.status_code
    if status in expected:
        return
    if status == 429 or status >= 500:
        raise_for_status(response, expected=expected, what=what)
    code = _oauth_error_code(response)
    detail = f" ({code})" if code else ""
    raise error(
        f"{what} failed with HTTP {status}{detail}",
        status_code=status,
        messages=parse_business_messages(response),
    )


async def oauth_password(
    ctx: ApiContext,
    *,
    client_id: str,
    client_secret: str,
    username: str,
    password: str,
) -> TokenResponse:
    """Step 1: Resource Owner Password Credentials grant → ``TWO_FACTOR`` token."""
    what = "OAuth password grant"
    response = await send(
        ctx,
        "POST",
        build_url(ctx.base_url, "/oauth/token"),
        what=what,
        headers=dict(_FORM_HEADERS),
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "password",
            "username": username,
            "password": password,
        },
    )
    if response.status_code in (400, 401):
        code = _oauth_error_code(response)
        raise AuthenticationError(
            "Invalid credentials" + (f" ({code})" if code else ""),
            status_code=response.status_code,
        )
    _raise_for_auth_status(response, what=what, error=AuthenticationError)
    return parse_token_response(response, what=what, require_refresh_token=False)


async def oauth_secondary(
    ctx: ApiContext,
    *,
    client_id: str,
    client_secret: str,
    initial_access_token: str,
) -> TokenResponse:
    """Step 5: exchange the TAN-activated token for one with banking scope."""
    what = "Secondary token exchange"
    response = await send(
        ctx,
        "POST",
        build_url(ctx.base_url, "/oauth/token"),
        what=what,
        headers=dict(_FORM_HEADERS),
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "cd_secondary",
            "token": initial_access_token,
        },
    )
    _raise_for_auth_status(response, what=what, error=AuthenticationError)
    return parse_token_response(response, what=what, require_refresh_token=True)


async def oauth_refresh(
    ctx: ApiContext,
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
) -> TokenResponse:
    """Step 6: refresh the access + refresh tokens.

    Neither the PDF nor the Swagger documents the refresh error answers; the
    mapping follows RFC 6749 §5.2 / RFC 6750 §3.1. Verified live
    (2026-12-13): a used refresh token is answered with ``400 invalid_grant``.

    * ``400``/``401`` with ``invalid_grant`` or ``invalid_token``, and
      ``401`` without an error code → :class:`TokenExpiredError` (the refresh
      token is dead; the client drops it). ``invalid_token`` is accepted with
      ``400`` too because it has been reported in practice for refreshes.
      ``403`` is not treated as a rejection.
    * ``400``/``401`` with any other error (``invalid_client``,
      ``unauthorized_client``, ``invalid_request``, ...) or ``400`` without
      code → :class:`AuthenticationError`: the request or the client
      credentials were refused, which says nothing about the refresh token.
    * ``429`` → :class:`RateLimitError`, ``5xx`` → :class:`ServerError`,
      other ``4xx`` (incl. ``408``) → :class:`ValidationError`, malformed
      ``200`` → :class:`ResponseFormatError`, transport failures →
      :class:`TransportError` / :class:`NetworkTimeoutError`.

    BusinessMessages are attached in every case. Which of these are retried
    is decided by the client.
    """
    what = "Token refresh"
    response = await send(
        ctx,
        "POST",
        build_url(ctx.base_url, "/oauth/token"),
        what=what,
        headers=dict(_FORM_HEADERS),
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    status = response.status_code
    if status in (400, 401):
        code = oauth_error_code(response)
        messages = parse_business_messages(response)
        detail = f"HTTP {status}, {code}" if code else f"HTTP {status}"
        if code in ("invalid_grant", "invalid_token") or (status == 401 and code is None):
            raise TokenExpiredError(
                f"Refresh token rejected ({detail})", status_code=status, messages=messages
            )
        raise AuthenticationError(
            f"Token refresh request refused ({detail}); the refresh token is kept",
            status_code=status,
            messages=messages,
        )
    raise_for_status(response, expected=_OK, what=what)
    return parse_token_response(
        response, what=what, require_refresh_token=True, error=ResponseFormatError
    )


async def oauth_revoke(ctx: ApiContext, *, access_token: str) -> None:
    """``DELETE /oauth/revoke`` (PDF §3.1.2) — invalidates access token,
    refresh token and session-TAN. Expects ``204``; ``200`` is tolerated.

    The PDF example sends only ``Accept``, ``Content-Type`` and
    ``Authorization`` (no ``x-http-request-info``), like the other
    ``/oauth`` calls; we follow it. Verified live (2026-12-13): ``204`` with the
    current access token, ``401`` with an older one (see COMDIRECT_API.md,
    Step 7).
    """
    what = "Token revoke"
    response = await send(
        ctx,
        "DELETE",
        build_url(ctx.base_url, "/oauth/revoke"),
        what=what,
        headers={**_FORM_HEADERS, "Authorization": f"Bearer {access_token}"},
    )
    raise_for_status(response, expected=frozenset({200, 204}), what=what)


# ---------------------------------------------------------------------------
# Session / TAN endpoints
# ---------------------------------------------------------------------------

_SESSIONS_PATH = "/api/session/clients/user/v1/sessions"
ONCE_AUTH_INFO_HEADER = "x-once-authentication-info"
# Step 3 request header: ask for a push-TAN instead of the preferred method
# (verified live 2026-12-13: works on the first validate call).
REQUEST_PUSH_TAN = '{"typ":"P_TAN_PUSH"}'


async def get_session_uuid(ctx: ApiContext, *, access_token: str) -> str:
    """Step 2: return the session ``identifier``."""
    what = "Session status request"
    response = await send(
        ctx,
        "GET",
        build_url(ctx.base_url, _SESSIONS_PATH),
        what=what,
        headers=ctx.bearer_headers(access_token),
    )
    _raise_for_auth_status(response, what=what, error=AuthenticationError)
    try:
        data = parse_json(response, what=what)
    except ResponseFormatError as e:
        raise AuthenticationError(str(e)) from e
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise AuthenticationError("No session data returned")
    identifier = data[0].get("identifier")
    if not isinstance(identifier, str) or not identifier:
        raise AuthenticationError("Session response has no identifier")
    return identifier


def _session_object(
    response: httpx.Response,
    *,
    what: str,
    session_uuid: str,
    error: type[ComdirectAPIError],
) -> dict[str, Any]:
    """Validate a ``Session`` response body: a JSON object for our session."""
    try:
        data = parse_json(response, what=what)
    except ResponseFormatError as e:
        raise error(str(e), status_code=response.status_code) from None
    if not isinstance(data, dict) or data.get("identifier") != session_uuid:
        raise error(f"{what}: response is not for the requested session")
    return data


async def create_tan_challenge(
    ctx: ApiContext, *, access_token: str, session_uuid: str
) -> dict[str, Any]:
    """Step 3: trigger a push-TAN challenge and return the parsed
    ``x-once-authentication-info`` header (``id``, ``typ``, ``link`` ...).

    Without a request header the server creates a challenge of the user's
    *preferred* TAN method (PDF §2.3), e.g. a photoTAN that this library
    cannot answer — and every challenge counts towards the lock after five
    unanswered ones. So push-TAN is requested explicitly. The PDF describes
    this header only for the *repeated* validate call (choosing another
    method after the first challenge); sending it on the first call was
    verified against the live API on 2026-12-13.

    Swagger documents ``200``; COMDIRECT_API.md observed ``201`` — both accepted.
    """
    what = "TAN challenge request"
    response = await send(
        ctx,
        "POST",
        build_url(ctx.base_url, f"{_SESSIONS_PATH}/{quote_segment(session_uuid)}/validate"),
        what=what,
        headers={
            **ctx.bearer_headers(access_token),
            "Content-Type": "application/json",
            ONCE_AUTH_INFO_HEADER: REQUEST_PUSH_TAN,
        },
        json_body={"identifier": session_uuid, "sessionTanActive": True, "activated2FA": True},
    )
    _raise_for_auth_status(
        response, what=what, error=AuthenticationError, expected=frozenset({200, 201})
    )
    _session_object(response, what=what, session_uuid=session_uuid, error=AuthenticationError)
    header = response.headers.get("x-once-authentication-info")
    if not header:
        raise AuthenticationError("Missing x-once-authentication-info header")
    try:
        info = json.loads(header)
    except ValueError as e:
        raise AuthenticationError("x-once-authentication-info header is not valid JSON") from e
    if not isinstance(info, dict):
        raise AuthenticationError("x-once-authentication-info header is not a JSON object")
    return info


async def poll_tan_status(
    ctx: ApiContext,
    *,
    access_token: str,
    poll_url: str,
    timeout: TimeoutArg = None,
) -> str:
    """Poll the push-TAN status once and return the ``status`` string.

    ``poll_url`` must already be resolved via :func:`resolve_server_link`.
    Raises :class:`RateLimitError` / :class:`ServerError` /
    :class:`TransportError` for transient problems and
    :class:`AuthenticationError` for everything else that is not ``200``.
    """
    what = "TAN status poll"
    response = await send(
        ctx, "GET", poll_url, what=what, headers=ctx.bearer_headers(access_token), timeout=timeout
    )
    _raise_for_auth_status(response, what=what, error=AuthenticationError)
    try:
        data = parse_json(response, what=what)
    except ResponseFormatError as e:
        raise AuthenticationError(str(e)) from e
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, str) or not status:
        raise AuthenticationError("TAN status response has no status")
    return status


async def activate_session(
    ctx: ApiContext,
    *,
    access_token: str,
    session_uuid: str,
    tan_challenge_id: str,
) -> None:
    """Step 4b: activate the session-TAN via ``PATCH``.

    The answer must be the ``Session`` object for ``session_uuid`` with
    ``sessionTanActive: true``; anything else raises
    :class:`SessionActivationError`.
    """
    what = "Session activation"
    response = await send(
        ctx,
        "PATCH",
        build_url(ctx.base_url, f"{_SESSIONS_PATH}/{quote_segment(session_uuid)}"),
        what=what,
        headers={
            **ctx.bearer_headers(access_token),
            "Content-Type": "application/json",
            "x-once-authentication-info": json.dumps({"id": tan_challenge_id}),
        },
        json_body={"identifier": session_uuid, "sessionTanActive": True, "activated2FA": True},
    )
    _raise_for_auth_status(response, what=what, error=SessionActivationError)
    session = _session_object(
        response, what=what, session_uuid=session_uuid, error=SessionActivationError
    )
    if session.get("sessionTanActive") is not True:
        raise SessionActivationError(f"{what}: session-TAN is not active after activation")


# ---------------------------------------------------------------------------
# Generic authenticated GETs
# ---------------------------------------------------------------------------


async def get_json(
    ctx: ApiContext,
    path: str,
    *,
    access_token: str,
    what: str,
    params: dict[str, str] | None = None,
    not_found: type[ComdirectAPIError] = NotFoundError,
) -> Any:
    """Authenticated ``GET`` that must answer ``200`` with a JSON body."""
    response = await send(
        ctx,
        "GET",
        build_url(ctx.base_url, path),
        what=what,
        headers=ctx.bearer_headers(access_token),
        params=params,
    )
    raise_for_status(response, expected=_OK, what=what, not_found=not_found)
    return parse_json(response, what=what)


async def get_document(
    ctx: ApiContext,
    path: str,
    *,
    access_token: str,
    accept: str,
    what: str,
) -> tuple[bytes, str]:
    """Authenticated binary download. Returns ``(content, content_type)``.

    Only ``200`` with a content type that matches one of the ``accept``
    media types counts as success. JSON media types (``application/json``,
    ``*+json``) are always rejected, even for ``accept="*/*"``: comdirect
    documents are PDF or HTML (Swagger ``produces``), so a JSON body is an
    error answer, never a "document".
    """
    response = await send(
        ctx,
        "GET",
        build_url(ctx.base_url, path),
        what=what,
        headers=ctx.bearer_headers(access_token, accept=accept),
    )
    raise_for_status(response, expected=_OK, what=what)
    content_type = response.headers.get("content-type", "")
    media_type = media_type_of(response)
    accepted = {a.split(";")[0].strip().lower() for a in accept.split(",") if a.strip()}
    if (
        not media_type
        or is_json_media_type(media_type)
        or (media_type not in accepted and "*/*" not in accepted)
    ):
        raise ResponseFormatError(
            f"{what}: unexpected content type {shown_media_type(media_type)}",
            status_code=response.status_code,
            messages=parse_business_messages(response),
        )
    return response.content, content_type
