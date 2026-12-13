"""The public ``ComdirectClient`` facade.

This class holds mutable session state (tokens, session id, HTTP client),
coordinates token refresh and login, runs the background refresh loop and
delegates the wire work to :mod:`comdirect_client.http_api` and
:mod:`comdirect_client.auth_flow`.

Persistent client pattern
-------------------------

Create the client once at application startup and reuse it. The background
refresh task keeps the tokens fresh, so a single process lifetime never needs
a second TAN approval::

    async with ComdirectClient(...) as client:
        if not client.is_authenticated():
            await client.authenticate()
        balances = await client.get_account_balances()
        transactions = await client.get_transactions(balances[0].accountId)

With ``token_storage_path`` the tokens survive restarts: entering the
``async with`` block (or the first API call) resumes the background refresh,
and no TAN is needed as long as the stored refresh token is still valid.

Concurrency model
-----------------

* **Refresh is single-flight.** All coroutines that need a refresh at the
  same time join one in-flight refresh. A refresh result is only applied if
  no other login/refresh changed the tokens in the meantime (token
  *generation* check).
* **401 handling.** Every API call goes through one request function. On a
  ``401`` it refreshes exactly once (coordinated with concurrent callers) and
  repeats the request once; all wrapped endpoints are idempotent ``GET``\\ s.
  A second ``401`` raises :class:`TokenExpiredError` without discarding the
  tokens (the refresh just proved them valid; a 401 can also mean a missing
  scope for that endpoint).
* **Permanent vs. transient refresh failures.** Only a rejected refresh
  token (``400``/``401``, e.g. ``invalid_grant``) drops the tokens and calls
  the reauth callback — exactly once per failure, with no lock held.
  Timeouts, connection errors, ``429`` and ``5xx`` keep the tokens; requests
  that cannot be sent before the request reached the server, ``429`` and
  ``503`` are retried with bounded backoff (``Retry-After`` honoured). A
  request that may have reached the server is *not* retried immediately,
  because the single-use refresh token may already have been rotated.
* **Login is single-flight.** Concurrent ``authenticate()`` calls wait for
  the same login (one TAN). A failed login never touches existing tokens and
  is never retried automatically.
"""

import asyncio
import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, TypeVar, Union

import httpx

from comdirect_client import http_api
from comdirect_client._redact import mask
from comdirect_client.auth_flow import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_POLL_TIMEOUT_SECONDS,
    AuthResult,
    TanStatusCallback,
    perform_authentication,
)
from comdirect_client.exceptions import (
    AccountNotFoundError,
    ComdirectAPIError,
    NotFoundError,
    RateLimitError,
    ResponseFormatError,
    ServerError,
    TokenExpiredError,
    TransportError,
)
from comdirect_client.models import AccountBalance, Transaction
from comdirect_client.models_brokerage import (
    Depot,
    DepotPosition,
    DepotTransaction,
    Instrument,
    Order,
)
from comdirect_client.models_messages import Document
from comdirect_client.models_reports import ProductBalance
from comdirect_client.token_storage import TokenPersistence, TokenStorageError, make_binding

logger = logging.getLogger(__name__)

T = TypeVar("T")

ReauthCallback = Callable[[str], Union[None, Awaitable[None]]]
QueryValue = Union[str, int, date, None]

MAX_PAGE_SIZE = 500
# Hard limit for fetch_all_booked_transactions (500 000 rows at full pages).
MAX_PAGES = 1000
# Refresh retry policy (see module docstring).
_REFRESH_MAX_RETRIES = 2
_REFRESH_RETRY_BASE_DELAY = 1.0
_REFRESH_MAX_RETRY_DELAY = 30.0
# Background loop backoff after a failed refresh.
_LOOP_BACKOFF_INITIAL = 5.0
_LOOP_BACKOFF_MAX = 60.0
# Below this remaining lifetime the current access token is not used anymore.
_ACCESS_TOKEN_SAFETY_MARGIN = timedelta(seconds=5)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _require_number(name: str, value: Any, *, minimum: float, maximum: float = math.inf) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return float(value)


def _query(pairs: Iterable[tuple[str, QueryValue]]) -> dict[str, str]:
    """Build query parameters, dropping ``None`` and formatting dates."""
    params: dict[str, str] = {}
    for key, value in pairs:
        if value is None:
            continue
        params[key] = value.isoformat() if isinstance(value, date) else str(value)
    return params


def _join_attrs(*parts: Optional[str]) -> Optional[str]:
    joined = ",".join(p for p in parts if p)
    return joined or None


_FIELD_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def _parse_item(factory: Callable[[dict[str, Any]], T], item: Any, *, what: str) -> T:
    """Convert one response object into a model.

    Shape problems (missing fields, wrong types, invalid amounts) become a
    :class:`ResponseFormatError` whose text names at most the missing field
    — never a value from the response — and has no chained cause.
    """
    try:
        if not isinstance(item, dict):
            raise TypeError
        return factory(item)
    except KeyError as e:
        key = e.args[0] if e.args else None
        detail = (
            f"missing field {key}"
            if isinstance(key, str) and _FIELD_NAME_RE.match(key)
            else "missing field"
        )
    except (TypeError, ValueError, ArithmeticError, AttributeError) as e:
        detail = f"invalid value ({type(e).__name__})"
    raise ResponseFormatError(f"{what}: unexpected item format, {detail}")


def _parse_items(
    factory: Callable[[dict[str, Any]], T], items: Iterable[Any], *, what: str
) -> list[T]:
    return [_parse_item(factory, item, what=what) for item in items]


def _row_key(item: dict[str, Any]) -> tuple[str, str]:
    """De-duplication key of a raw transaction row across pages."""
    reference = item.get("reference")
    if isinstance(reference, str) and reference:
        return ("ref", reference)
    canonical = json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
    return ("row", hashlib.sha256(canonical.encode("utf-8")).hexdigest())


class ComdirectClient:
    """Async client for the comdirect banking API.

    Positional parameters match the published 0.1.0 release; everything
    added later is keyword-only.

    :param base_url: API base URL; must be ``https`` unless
        ``allow_insecure_http=True`` (local test servers only).
    :param reauth_callback: called with a reason string when the tokens were
        dropped because the refresh token was rejected
        (``"token_refresh_failed"`` or ``"automatic_refresh_failed"``).
    :param token_refresh_threshold_seconds: refresh this many seconds before
        expiry (1-3600; capped at half the token lifetime at runtime).
    :param token_storage_path: persist tokens in this file (see
        :mod:`comdirect_client.token_storage`). The file is locked for the
        lifetime of the client.
    :param tan_timeout_seconds: how long to wait for push-TAN approval.
    :param tan_poll_interval_seconds: push-TAN polling interval (shorter
        than ``tan_timeout_seconds``; comdirect recommends 1 s).
    :param http_client: optional pre-configured ``httpx.AsyncClient``; it is
        not closed by :meth:`close`.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        username: str,
        password: str,
        base_url: str = http_api.DEFAULT_BASE_URL,
        reauth_callback: Optional[ReauthCallback] = None,
        token_refresh_threshold_seconds: int = 120,
        timeout_seconds: float = 30.0,
        token_storage_path: Optional[str] = None,
        *,
        tan_status_callback: Optional[TanStatusCallback] = None,
        tan_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
        tan_poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        allow_insecure_http: bool = False,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.username = username
        self._password = password  # underscored to reduce accidental log leakage
        self.base_url = http_api.normalize_base_url(
            base_url, allow_insecure_http=allow_insecure_http
        )
        self.reauth_callback = reauth_callback
        self.tan_status_callback = tan_status_callback
        self.token_refresh_threshold = _require_number(
            "token_refresh_threshold_seconds",
            token_refresh_threshold_seconds,
            minimum=1,
            maximum=3600,
        )
        self.timeout_seconds = _require_number("timeout_seconds", timeout_seconds, minimum=0.001)
        self.tan_timeout_seconds = _require_number(
            "tan_timeout_seconds", tan_timeout_seconds, minimum=0.001
        )
        self.tan_poll_interval_seconds = _require_number(
            "tan_poll_interval_seconds",
            tan_poll_interval_seconds,
            minimum=0.001,
        )
        if self.tan_poll_interval_seconds >= self.tan_timeout_seconds:
            raise ValueError("tan_poll_interval_seconds must be shorter than tan_timeout_seconds")
        if self.tan_poll_interval_seconds < 1.0:
            logger.warning(
                "tan_poll_interval_seconds below 1s may trigger rate limiting at comdirect"
            )

        self._token_storage = TokenPersistence(
            token_storage_path,
            binding=make_binding(client_id, username, http_api.api_origin(self.base_url)),
        )

        # Mutable session state.
        self._session_id: str = uuid.uuid4().hex  # PDF §1.2.2: max. 32 hex characters
        self._request_ids = http_api.RequestIdGenerator()
        self._access_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._token_expiry: Optional[datetime] = None
        self._token_lifetime: Optional[int] = None
        self._token_generation = 0
        self._refresh_inflight: Optional[asyncio.Future[None]] = None
        self._refresh_inflight_generation = -1
        self._auth_task: Optional[asyncio.Task[None]] = None
        self._refresh_task: Optional[asyncio.Task[None]] = None
        self._closed = False

        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=self.timeout_seconds)

        # Lock before reading, so two instances never use one token file.
        self._token_storage.acquire_lock()
        self._try_restore_tokens()
        logger.info("ComdirectClient initialized")

    def __repr__(self) -> str:
        return (
            f"ComdirectClient(base_url={self.base_url!r}, "
            f"authenticated={self.is_authenticated()})"
        )

    @property
    def _ctx(self) -> http_api.ApiContext:
        return http_api.ApiContext(
            http=self._http_client,
            base_url=self.base_url,
            session_id=self._session_id,
            request_ids=self._request_ids,
        )

    # ------------------------------------------------------------------
    # Context manager / lifecycle
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "ComdirectClient":
        self._start_refresh_task()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Stop background work, close the HTTP client and release the token
        file lock. Tokens stay in memory and on disk (use :meth:`logout` to
        invalidate them). Idempotent."""
        if self._closed:
            return
        self._closed = True
        await self._stop_refresh_task()
        for pending in (self._auth_task, self._refresh_inflight):
            if pending is not None and not pending.done():
                pending.cancel()
                try:
                    await pending
                except BaseException:  # noqa: BLE001 — shutting down
                    pass
        if self._owns_http_client:
            await self._http_client.aclose()
        self._token_storage.release_lock()
        logger.info("ComdirectClient closed")

    async def logout(self) -> bool:
        """Revoke the tokens server-side (``DELETE /oauth/revoke``) and drop
        them locally, including the token file.

        Unlike :meth:`close`, this ends the comdirect session: the next use
        requires a full login with TAN. Local state is always cleared; the
        return value tells whether the server confirmed the revocation
        (``401`` counts as confirmed — the token was already invalid).
        The client stays usable for a new :meth:`authenticate`.
        """
        self._check_open()
        await self._stop_refresh_task()
        if self._auth_task is not None and not self._auth_task.done():
            self._auth_task.cancel()
        token = self._access_token
        revoked = False
        if token:
            try:
                await http_api.oauth_revoke(self._ctx, access_token=token)
                revoked = True
            except TokenExpiredError:
                revoked = True
            except ComdirectAPIError as e:
                logger.warning(
                    "Token revoke failed (%s); local tokens are cleared anyway", type(e).__name__
                )
        self._drop_tokens()
        logger.info("Logged out")
        return revoked

    # ------------------------------------------------------------------
    # Authentication state
    # ------------------------------------------------------------------

    def is_authenticated(self) -> bool:
        """Return True if tokens are loaded — even expired ones.

        The refresh token may still be valid, so this method is deliberately
        lenient. Use ``get_token_expiry`` to inspect the access token.
        """
        return self._access_token is not None and self._token_expiry is not None

    def get_token_expiry(self) -> Optional[datetime]:
        """Return the current access token's expiry as a UTC-aware datetime."""
        return self._token_expiry

    def register_reauth_callback(self, callback: ReauthCallback) -> None:
        """Register (or replace) the reauth callback."""
        self.reauth_callback = callback

    def register_tan_status_callback(self, callback: TanStatusCallback) -> None:
        """Register (or replace) the TAN status callback."""
        self.tan_status_callback = callback

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def authenticate(self) -> None:
        """Run the full 5-step login (push-TAN required).

        Concurrent calls share one login and one TAN. Cancelling a waiting
        caller does not abort the login; :meth:`close` does. A failed login
        leaves existing tokens untouched and is never retried automatically.
        """
        self._check_open()
        task = self._auth_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._run_authentication())
            task.add_done_callback(_consume_exception)
            self._auth_task = task
        else:
            logger.info("Authentication already in progress; waiting for it")
        await asyncio.shield(task)

    async def _run_authentication(self) -> None:
        logger.info("Starting authentication flow")
        result = await perform_authentication(
            self._ctx,
            client_id=self.client_id,
            client_secret=self.client_secret,
            username=self.username,
            password=self._password,
            tan_status_callback=self.tan_status_callback,
            tan_timeout_seconds=self.tan_timeout_seconds,
            tan_poll_interval_seconds=self.tan_poll_interval_seconds,
            request_timeout_seconds=self.timeout_seconds,
        )
        self._set_tokens(result)
        self._start_refresh_task()
        logger.info("Authentication successful")

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    async def refresh_token(self) -> bool:
        """Refresh the access + refresh tokens now. Returns True on success.

        Returns False if there is no refresh token, if it was rejected (tokens
        are dropped and the reauth callback runs) or on a transient failure
        (tokens are kept). Never raises for refresh failures.
        """
        if not self._refresh_token:
            logger.error("No refresh token available")
            return False
        try:
            await self._refresh(self._token_generation, force=True)
        except ComdirectAPIError as e:
            logger.warning("Token refresh failed: %s", type(e).__name__)
            return False
        return True

    async def _refresh(
        self, observed_generation: int, *, force: bool = False, reason: str = "token_refresh_failed"
    ) -> None:
        """Single-flight refresh.

        If the tokens changed since the caller looked at them
        (``observed_generation``), someone else already refreshed or logged
        in (or the tokens were dropped) and no new refresh is started.
        """
        if self._token_generation != observed_generation:
            if self._access_token is None:
                raise TokenExpiredError("Not authenticated")
            return
        if not force and not self._needs_refresh():
            return
        inflight = self._refresh_inflight
        if (
            inflight is None
            or inflight.done()
            or self._refresh_inflight_generation != observed_generation
        ):
            # Only join a refresh that works on the same token generation; a
            # refresh started for older tokens will discard its result.
            inflight = asyncio.ensure_future(self._do_refresh(reason))
            inflight.add_done_callback(_consume_exception)
            self._refresh_inflight = inflight
            self._refresh_inflight_generation = observed_generation
        await asyncio.shield(inflight)

    async def _do_refresh(self, reason: str) -> None:
        refresh_token = self._refresh_token
        if refresh_token is None:
            raise TokenExpiredError("No refresh token available")
        generation = self._token_generation
        logger.info("Refreshing token")
        try:
            tokens = await self._call_refresh_with_retry(refresh_token)
        except TokenExpiredError:
            if self._token_generation != generation:
                # A login/refresh replaced the tokens meanwhile — keep them.
                logger.info("Refresh token rejected, but tokens were replaced meanwhile")
                return
            logger.warning("Refresh token rejected; a new login is required")
            self._drop_tokens()
            await self._invoke_reauth_callback(reason)
            raise
        if self._token_generation != generation:
            logger.info("Discarding refresh result: tokens were replaced meanwhile")
            return
        assert tokens.refresh_token is not None
        self._set_tokens(
            AuthResult(
                access_token=tokens.access_token,
                refresh_token=tokens.refresh_token,
                expires_in=tokens.expires_in,
            )
        )
        self._start_refresh_task()
        logger.info("Token refreshed, expires in %ds", tokens.expires_in)

    async def _call_refresh_with_retry(self, refresh_token: str) -> http_api.TokenResponse:
        delay = _REFRESH_RETRY_BASE_DELAY
        attempt = 0
        while True:
            try:
                return await http_api.oauth_refresh(
                    self._ctx,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    refresh_token=refresh_token,
                )
            except RateLimitError as e:
                wait = e.retry_after if e.retry_after is not None else delay
                retryable = True
                error: ComdirectAPIError = e
            except ServerError as e:
                wait, retryable, error = delay, e.status_code == 503, e
            except TransportError as e:
                # Only safe if the request never reached the server; otherwise
                # the refresh token may already be rotated.
                wait, retryable, error = delay, not e.request_sent, e
            if not retryable or attempt >= _REFRESH_MAX_RETRIES or wait > _REFRESH_MAX_RETRY_DELAY:
                raise error
            attempt += 1
            logger.warning(
                "Transient token refresh failure (%s); retry %d in %.1fs",
                type(error).__name__,
                attempt,
                wait,
            )
            await asyncio.sleep(wait)
            delay *= 2

    def _effective_threshold(self) -> float:
        threshold = self.token_refresh_threshold
        if self._token_lifetime:
            threshold = min(threshold, self._token_lifetime / 2)
        return threshold

    def _seconds_until_refresh(self) -> float:
        if self._token_expiry is None:
            return math.inf
        refresh_at = self._token_expiry - timedelta(seconds=self._effective_threshold())
        return (refresh_at - _utc_now()).total_seconds()

    def _needs_refresh(self) -> bool:
        return self._seconds_until_refresh() <= 0

    def _access_token_usable(self) -> bool:
        return (
            self._access_token is not None
            and self._token_expiry is not None
            and self._token_expiry - _ACCESS_TOKEN_SAFETY_MARGIN > _utc_now()
        )

    async def _ensure_fresh_token(self) -> None:
        """Refresh ahead of expiry so requests rarely hit a 401.

        A transient refresh failure is tolerated while the current access
        token is still valid; otherwise it propagates.
        """
        self._check_open()
        if not self.is_authenticated():
            raise TokenExpiredError("Not authenticated")
        self._start_refresh_task()
        if not self._needs_refresh():
            return
        logger.debug("Token near expiry — refreshing before request")
        try:
            await self._refresh(self._token_generation)
        except TokenExpiredError:
            raise
        except ComdirectAPIError as e:
            if self._access_token_usable():
                logger.warning(
                    "Token refresh failed (%s); continuing with the still valid access token",
                    type(e).__name__,
                )
                return
            raise

    # ------------------------------------------------------------------
    # Central request function
    # ------------------------------------------------------------------

    async def _authorized(self, call: Callable[[str], Awaitable[T]]) -> T:
        """Run ``call(access_token)``; on ``401`` refresh once and retry once.

        Only used for idempotent requests (all wrapped endpoints are GETs).
        """
        await self._ensure_fresh_token()
        generation = self._token_generation
        try:
            return await call(self._require_access_token())
        except TokenExpiredError as e:
            if e.status_code != 401:
                raise
            logger.info("API answered 401; refreshing the token once and retrying")
        await self._refresh(generation, force=True)
        try:
            return await call(self._require_access_token())
        except TokenExpiredError as e:
            if e.status_code != 401:
                raise
            raise TokenExpiredError(
                "API rejected the access token even after a refresh",
                status_code=401,
                messages=e.messages,
            ) from e

    async def _get_json(
        self,
        path: str,
        *,
        what: str,
        params: Optional[dict[str, str]] = None,
        not_found: type[ComdirectAPIError] = NotFoundError,
    ) -> Any:
        return await self._authorized(
            lambda token: http_api.get_json(
                self._ctx,
                path,
                access_token=token,
                what=what,
                params=params or None,
                not_found=not_found,
            )
        )

    async def _get_values(
        self,
        path: str,
        *,
        what: str,
        params: Optional[dict[str, str]] = None,
        not_found: type[ComdirectAPIError] = NotFoundError,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        data = await self._get_json(path, what=what, params=params, not_found=not_found)
        return http_api.values_and_paging(data, what=what)

    # ------------------------------------------------------------------
    # Banking endpoints
    # ------------------------------------------------------------------

    async def get_account_balances(
        self,
        with_attributes: bool = True,
        without_attributes: Optional[str] = None,
    ) -> list[AccountBalance]:
        """Return all account balances for the logged-in customer.

        With ``with_attributes=False`` the API omits the ``account`` master
        data and :attr:`AccountBalance.account` is ``None``.
        """
        params = _query(
            [
                (
                    "without-attr",
                    _join_attrs(None if with_attributes else "account", without_attributes),
                )
            ]
        )
        values, _ = await self._get_values(
            "/api/banking/clients/user/v2/accounts/balances", what="account balances", params=params
        )
        balances = _parse_items(AccountBalance.from_dict, values, what="account balances")
        logger.info("Retrieved %d account balances", len(balances))
        return balances

    async def get_transactions(
        self,
        account_id: str,
        transaction_state: Optional[str] = None,
        transaction_direction: Optional[str] = None,
        paging_first: Optional[int] = None,
        with_attributes: bool = True,
        without_attributes: Optional[str] = None,
        *,
        min_booking_date: Optional[Union[str, date]] = None,
        max_booking_date: Optional[Union[str, date]] = None,
        paging_count: Optional[int] = MAX_PAGE_SIZE,
    ) -> list[Transaction]:
        """Fetch one page of transactions for an account.

        The positional parameters are those of 0.1.0. Keyword-only additions
        (empirically verified, see ``COMDIRECT_API.md``):

        * ``min_booking_date`` / ``max_booking_date`` — ISO date range;
          ``min_booking_date`` also unlocks history older than ~6 months.
        * ``paging_count`` — page size, 1-500 (server cap). Defaults to 500;
          ``None`` sends no value (server default: 20).

        ``paging_first > 0`` requires ``transaction_state="BOOKED"``. To get
        every booked transaction use :meth:`fetch_all_booked_transactions`.
        """
        transactions, _, _ = await self._get_transactions_page(
            account_id,
            transaction_state=transaction_state,
            transaction_direction=transaction_direction,
            paging_first=paging_first,
            with_attributes=with_attributes,
            without_attributes=without_attributes,
            min_booking_date=min_booking_date,
            max_booking_date=max_booking_date,
            paging_count=paging_count,
        )
        return transactions

    async def _get_transactions_page(
        self,
        account_id: str,
        *,
        transaction_state: Optional[str],
        transaction_direction: Optional[str],
        paging_first: Optional[int],
        with_attributes: bool,
        without_attributes: Optional[str],
        min_booking_date: Optional[Union[str, date]],
        max_booking_date: Optional[Union[str, date]],
        paging_count: Optional[int],
    ) -> tuple[list[Transaction], dict[str, Any], list[dict[str, Any]]]:
        if paging_count is not None:
            _require_number("paging_count", paging_count, minimum=1, maximum=MAX_PAGE_SIZE)
        if paging_first is not None:
            _require_number("paging_first", paging_first, minimum=0)
        params = _query(
            [
                ("transactionState", transaction_state),
                ("transactionDirection", transaction_direction),
                ("paging-first", paging_first),
                ("paging-count", paging_count),
                ("min-bookingDate", min_booking_date),
                ("max-bookingDate", max_booking_date),
                (
                    "without-attr",
                    _join_attrs(None if with_attributes else "account", without_attributes),
                ),
            ]
        )
        values, paging = await self._get_values(
            f"/api/banking/v1/accounts/{http_api.quote_segment(account_id)}/transactions",
            what="transactions",
            params=params,
            not_found=AccountNotFoundError,
        )
        transactions = _parse_items(Transaction.from_dict, values, what="transactions")
        logger.info("Retrieved %d transactions for account %s", len(transactions), mask(account_id))
        return transactions, paging, values

    async def fetch_all_booked_transactions(
        self,
        account_id: str,
        min_booking_date: Union[str, date] = "2000-01-01",
        transaction_direction: Optional[str] = None,
    ) -> list[Transaction]:
        """Walk every booked transaction on an account, bypassing the 500 cap.

        Strategy from ``COMDIRECT_API.md`` §"Pagination rules": force
        ``transactionState=BOOKED``, widen ``min-bookingDate`` and advance
        ``paging-first`` by the number of rows actually received.

        Stops when ``paging.matches`` is reached or a short or empty page
        arrives. Duplicates across pages (e.g. a booking landing while we
        page) are removed by ``reference``; rows without a reference by their
        complete content (identical rows within one page are all kept).

        Raises :class:`ResponseFormatError` instead of returning an
        incomplete list if the server returns a page for another offset
        (``paging.index``), a page brings no new rows (server ignores
        ``paging-first``) or more than :data:`MAX_PAGES` pages would be
        needed.
        """
        all_transactions: list[Transaction] = []
        seen: set[tuple[str, str]] = set()
        offset = 0
        for _ in range(MAX_PAGES):
            page, paging, raw_rows = await self._get_transactions_page(
                account_id,
                transaction_state="BOOKED",
                transaction_direction=transaction_direction,
                paging_first=offset,
                with_attributes=True,
                without_attributes=None,
                min_booking_date=min_booking_date,
                max_booking_date=None,
                paging_count=MAX_PAGE_SIZE,
            )
            index = paging.get("index")
            if isinstance(index, int) and not isinstance(index, bool) and index != offset:
                raise ResponseFormatError(
                    f"transactions: server returned page index {index} for offset {offset}"
                )
            if not page:
                return all_transactions
            page_keys: set[tuple[str, str]] = set()
            new = 0
            for tx, row in zip(page, raw_rows):
                key = _row_key(row)
                if key in seen or (key[0] == "ref" and key in page_keys):
                    continue
                page_keys.add(key)
                all_transactions.append(tx)
                new += 1
            if new == 0:
                raise ResponseFormatError(
                    f"transactions: page at offset {offset} made no progress "
                    "(server ignores paging-first?)"
                )
            seen |= page_keys
            offset += len(page)
            matches = paging.get("matches")
            if isinstance(matches, int) and not isinstance(matches, bool):
                if offset >= matches:
                    return all_transactions
            elif len(page) < MAX_PAGE_SIZE:
                return all_transactions
        raise ResponseFormatError(f"transactions: page limit ({MAX_PAGES}) reached")

    # ------------------------------------------------------------------
    # Brokerage endpoints (read-only)
    # ------------------------------------------------------------------

    async def get_depots(self) -> list[Depot]:
        """Return the customer's depots (securities accounts)."""
        values, _ = await self._get_values("/api/brokerage/clients/user/v3/depots", what="depots")
        return _parse_items(Depot.from_dict, values, what="depots")

    async def get_depot_positions(
        self,
        depot_id: str,
        with_instrument: bool = True,
        without_attributes: Optional[str] = None,
    ) -> list[DepotPosition]:
        """Return the holdings inside a specific depot.

        ``with_instrument=True`` includes the nested ``instrument`` object.
        """
        params = _query(
            [
                ("with-attr", "instrument" if with_instrument else None),
                ("without-attr", without_attributes),
            ]
        )
        values, _ = await self._get_values(
            f"/api/brokerage/v3/depots/{http_api.quote_segment(depot_id)}/positions",
            what="depot positions",
            params=params,
        )
        return _parse_items(DepotPosition.from_dict, values, what="depot positions")

    async def get_depot_position(
        self,
        depot_id: str,
        position_id: str,
        with_instrument: bool = True,
    ) -> DepotPosition:
        """Return one specific holding inside a depot."""
        data = await self._get_json(
            f"/api/brokerage/v3/depots/{http_api.quote_segment(depot_id)}"
            f"/positions/{http_api.quote_segment(position_id)}",
            what="depot position",
            params=_query([("with-attr", "instrument" if with_instrument else None)]),
        )
        return _parse_item(DepotPosition.from_dict, data, what="depot position")

    async def get_depot_transactions(
        self,
        depot_id: str,
        wkn: Optional[str] = None,
        isin: Optional[str] = None,
        instrument_id: Optional[str] = None,
        booking_status: Optional[str] = None,  # BOOKED / NOTBOOKED / BOTH
        transaction_direction: Optional[str] = None,  # IN / OUT
        transaction_type: Optional[str] = None,  # BUY / SELL / TRANSFER_IN / TRANSFER_OUT
        min_booking_date: Optional[Union[str, date]] = None,
        max_booking_date: Optional[Union[str, date]] = None,
        min_transaction_value: Optional[str] = None,
        max_transaction_value: Optional[str] = None,
    ) -> list[DepotTransaction]:
        """Return buy/sell/transfer history for a depot.

        ``min_booking_date`` accepts an ISO date or a negative offset such as
        ``-10d`` (Swagger). Filter provenance: ``isin``, ``wkn``,
        ``instrumentId`` and ``min-bookingDate`` are in the Swagger;
        ``bookingStatus``, ``transactionDirection``, ``transactionType``,
        ``max-bookingDate`` and ``min-``/``max-transactionValue`` are only
        listed in the PDF (§5.1.4) and have not been verified live.
        """
        params = _query(
            [
                ("wkn", wkn),
                ("isin", isin),
                ("instrumentId", instrument_id),
                ("bookingStatus", booking_status),
                ("transactionDirection", transaction_direction),
                ("transactionType", transaction_type),
                ("min-bookingDate", min_booking_date),
                ("max-bookingDate", max_booking_date),
                ("min-transactionValue", min_transaction_value),
                ("max-transactionValue", max_transaction_value),
            ]
        )
        values, _ = await self._get_values(
            f"/api/brokerage/v3/depots/{http_api.quote_segment(depot_id)}/transactions",
            what="depot transactions",
            params=params,
        )
        return _parse_items(DepotTransaction.from_dict, values, what="depot transactions")

    async def get_depot_orders(
        self,
        depot_id: str,
        order_status: Optional[str] = None,
        venue_id: Optional[str] = None,
        order_type: Optional[str] = None,
        side: Optional[str] = None,
        isin: Optional[str] = None,
        wkn: Optional[str] = None,
        instrument_id: Optional[str] = None,
        min_creation_timestamp: Optional[str] = None,
        max_creation_timestamp: Optional[str] = None,
    ) -> list[Order]:
        """Return the order book for a depot.

        All filters are documented in the Swagger. Timestamps use the UTC
        format ``YYYY-MM-DDThh:mm:ss,ff``.
        """
        params = _query(
            [
                ("orderStatus", order_status),
                ("venueId", venue_id),
                ("orderType", order_type),
                ("side", side),
                ("isin", isin),
                ("wkn", wkn),
                ("instrumentId", instrument_id),
                ("min-creationTimeStamp", min_creation_timestamp),
                ("max-creationTimeStamp", max_creation_timestamp),
            ]
        )
        values, _ = await self._get_values(
            f"/api/brokerage/depots/{http_api.quote_segment(depot_id)}/v3/orders",
            what="depot orders",
            params=params,
        )
        return _parse_items(Order.from_dict, values, what="depot orders")

    async def get_order(self, order_id: str) -> Order:
        """Return one order, including all executions."""
        data = await self._get_json(
            f"/api/brokerage/v3/orders/{http_api.quote_segment(order_id)}", what="order"
        )
        return _parse_item(Order.from_dict, data, what="order")

    async def get_instrument(
        self,
        instrument_id: str,
        with_attributes: Optional[str] = None,
    ) -> Instrument:
        """Look up an instrument by WKN, ISIN, mnemonic or UUID.

        Raises :class:`NotFoundError` if the API returns no instrument.
        Attributes requested via ``with_attributes`` (e.g.
        ``"staticData,derivativeData"``) are kept on the returned object.
        """
        values, _ = await self._get_values(
            f"/api/brokerage/v1/instruments/{http_api.quote_segment(instrument_id)}",
            what="instrument",
            params=_query([("with-attr", with_attributes)]),
        )
        if not values:
            raise NotFoundError("No instrument found for the given identifier")
        return _parse_item(Instrument.from_dict, values[0], what="instrument")

    # ------------------------------------------------------------------
    # Messages / documents
    # ------------------------------------------------------------------

    async def get_documents(
        self,
        min_document_date: Optional[Union[str, date]] = None,
        max_document_date: Optional[Union[str, date]] = None,
        paging_count: Optional[int] = None,
        paging_first: Optional[int] = None,
    ) -> list[Document]:
        """List documents in the customer's PostBox.

        ``paging_count`` / ``paging_first`` are documented in the Swagger.
        ``min_document_date`` / ``max_document_date`` are **experimental**:
        they appear neither in the Swagger nor in the PDF and have not been
        verified against production — the server may ignore them.
        """
        params = _query(
            [
                ("min-documentDate", min_document_date),
                ("max-documentDate", max_document_date),
                ("paging-count", paging_count),
                ("paging-first", paging_first),
            ]
        )
        values, _ = await self._get_values(
            "/api/messages/clients/user/v2/documents", what="documents", params=params
        )
        return _parse_items(Document.from_dict, values, what="documents")

    async def get_document_content(
        self,
        document_id: str,
        predocument: bool = False,
        accept: str = "application/pdf, text/html",
    ) -> tuple[bytes, str]:
        """Download a document as raw bytes.

        Returns ``(content, content_type)``. Only a ``200`` response whose
        ``Content-Type`` matches ``accept`` is returned; anything else (for
        example a JSON error body) raises. See COMDIRECT_API.md §11 for why
        the default JSON ``Accept`` header cannot be used here.
        """
        suffix = "/predocument" if predocument else ""
        path = f"/api/messages/v2/documents/{http_api.quote_segment(document_id)}{suffix}"
        return await self._authorized(
            lambda token: http_api.get_document(
                self._ctx, path, access_token=token, accept=accept, what="document content"
            )
        )

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------

    async def get_all_balances(
        self,
        product_type: Optional[str] = None,
        client_connection_type: Optional[str] = None,
        target_client_id: Optional[str] = None,
        without_attributes: Optional[str] = None,
    ) -> list[ProductBalance]:
        """Consolidated balance view across accounts, depots, cards, loans,
        and fixed-term savings.

        Filter with ``product_type`` (e.g. ``ACCOUNT``, ``DEPOT``, ``CARD``,
        ``INSTALLMENT_LOAN``, ``FIXED_TERM_SAVINGS``),
        ``client_connection_type`` or ``target_client_id``. The per-entry
        ``balance`` field is returned as a raw dict because its shape
        depends on ``productType`` — see ``ProductBalance`` for details.
        """
        params = _query(
            [
                ("productType", product_type),
                ("clientConnectionType", client_connection_type),
                ("targetClientId", target_client_id),
                ("without-attr", without_attributes),
            ]
        )
        values, _ = await self._get_values(
            "/api/reports/participants/user/v1/allbalances", what="all balances", params=params
        )
        return _parse_items(ProductBalance.from_dict, values, what="all balances")

    # ------------------------------------------------------------------
    # Token state helpers
    # ------------------------------------------------------------------

    def _set_tokens(self, result: AuthResult) -> None:
        self._access_token = result.access_token
        self._refresh_token = result.refresh_token
        self._token_expiry = _utc_now() + timedelta(seconds=result.expires_in)
        self._token_lifetime = result.expires_in
        self._token_generation += 1
        self._save_tokens_to_storage()

    def _drop_tokens(self) -> None:
        """Drop tokens from memory AND persistent storage."""
        self._access_token = None
        self._refresh_token = None
        self._token_expiry = None
        self._token_lifetime = None
        self._token_generation += 1
        try:
            self._token_storage.clear_tokens()
        except TokenStorageError as e:
            logger.error("Failed to delete the token file: %s", type(e).__name__)
        logger.debug("Tokens cleared (memory + storage)")

    # Backwards-compatible alias used by older code/tests.
    _clear_tokens = _drop_tokens

    def _check_open(self) -> None:
        if self._closed:
            raise ComdirectAPIError("Client is closed")

    def _require_access_token(self) -> str:
        if self._access_token is None:
            raise TokenExpiredError("Not authenticated")
        return self._access_token

    def _save_tokens_to_storage(self) -> None:
        if self._access_token and self._refresh_token and self._token_expiry:
            try:
                self._token_storage.save_tokens(
                    self._access_token,
                    self._refresh_token,
                    self._token_expiry,
                    token_lifetime=self._token_lifetime,
                )
            except TokenStorageError as e:
                logger.warning("Failed to save tokens to storage: %s", e)

    def _try_restore_tokens(self) -> None:
        """Best-effort restore on construction.

        The background refresh task needs a running event loop, so it starts
        on ``async with`` / the first API call / ``authenticate``.
        """
        try:
            tokens = self._token_storage.load_tokens()
        except TokenStorageError as e:
            logger.warning("Failed to restore tokens from storage: %s", e)
            return
        if tokens:
            self._access_token, self._refresh_token, self._token_expiry = tokens
            self._token_lifetime = self._token_storage.last_token_lifetime
            self._token_generation += 1
            logger.info("Tokens restored from storage")

    # ------------------------------------------------------------------
    # Background refresh loop
    # ------------------------------------------------------------------

    def _start_refresh_task(self) -> None:
        if self._closed or not self.is_authenticated() or self._refresh_token is None:
            return
        if self._refresh_task and not self._refresh_task.done():
            return
        try:
            self._refresh_task = asyncio.get_running_loop().create_task(self._refresh_loop())
        except RuntimeError:
            logger.debug("No running event loop; background refresh starts later")
            return
        logger.debug("Token refresh task started")

    async def _stop_refresh_task(self) -> None:
        task = self._refresh_task
        self._refresh_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            logger.debug("Token refresh task cancelled")

    async def _refresh_loop(self) -> None:
        """Sleep until the token is close to expiry, refresh, repeat.

        Survives transient failures with capped exponential backoff; stops
        only when the tokens are gone (rejected refresh token, logout).
        """
        backoff = _LOOP_BACKOFF_INITIAL
        while True:
            if not self.is_authenticated() or self._refresh_token is None:
                logger.debug("No tokens; background refresh stops")
                return
            delay = self._seconds_until_refresh()
            if delay > 0:
                await asyncio.sleep(min(delay, 3600.0))
                continue
            try:
                await self._refresh(self._token_generation, reason="automatic_refresh_failed")
                backoff = _LOOP_BACKOFF_INITIAL
            except TokenExpiredError:
                logger.error("Automatic token refresh failed permanently; stopping loop")
                return
            except Exception as e:  # noqa: BLE001 — the loop must not die
                logger.warning(
                    "Automatic token refresh failed (%s); retrying in %.0fs",
                    type(e).__name__,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _LOOP_BACKOFF_MAX)

    # ------------------------------------------------------------------
    # Reauth callback
    # ------------------------------------------------------------------

    async def _invoke_reauth_callback(self, reason: str) -> None:
        """Call the user-supplied reauth callback (sync or async).

        Never clears tokens itself: the caller has already dropped the
        rejected ones, and tokens acquired later must survive.
        """
        logger.warning("Reauthentication required — reason: %s", reason)
        if self.reauth_callback is None:
            logger.warning("Reauth required but no callback registered")
            return
        try:
            result = self.reauth_callback(reason)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:  # noqa: BLE001 — user code shouldn't break the client
            logger.error("Error in reauth callback: %s", type(e).__name__)


def _consume_exception(future: "asyncio.Future[Any]") -> None:
    """Mark a background future's exception as retrieved (avoids noisy
    'exception was never retrieved' warnings when all waiters cancelled)."""
    if not future.cancelled():
        future.exception()


__all__ = ["ComdirectClient", "ReauthCallback"]
