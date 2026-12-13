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

Lifecycle state machine
-----------------------

* **Tokens**: none → valid (login, restore) → valid (refresh) or none
  (refresh rejected, logout). Each change is a new *generation*; refresh and
  login results apply only to the generation they started from.
* **Per generation** a refresh can leave two states, both saved in the token
  file: *unknown* (it may have been processed: read timeout, ``5xx``,
  ``408``, malformed/undecodable ``200``, aborted on the wire, crash) — never
  resent automatically, only by :meth:`ComdirectClient.refresh_token`;
  *blocked* until a not-before time (connect error, ``429``, refused, token
  file not writable) — for everyone. A loaded block is capped at 24 h and the
  capped end is written back.
* **Write-ahead**: before a refresh token is sent, *unknown* is saved
  (``fsync``); if that fails, nothing is sent. Afterwards the file is updated:
  new tokens (success), deleted (rejected), mark withdrawn (not sent/refused)
  or left as is (unknown). A kill mid-refresh therefore reads as *unknown*.
* **Refresh** = one shielded task per generation; callers only wait for it.
  A caller's cancellation never aborts it; ``close()``/``logout()`` abort it
  after ``timeout_seconds`` + 1 s, which counts as *unknown*.
* **Requests**: open check right before every send; on ``401`` one shared
  refresh and one repeat (all endpoints are idempotent ``GET``\\ s).
* **logout()** (exclusive lock): detaches and cancels login, loop and reauth
  callbacks, settles the refresh, revokes with a valid access token
  (refreshing first only if the outcome is known — also while ``close()``
  waits), always clears local state. Callbacks from before the logout cannot
  log in again; a login requested during it is a new one, started after it.
* **close()** = one shielded cleanup task shared by all callers: let a logout
  that began finish, stop loop, login and callbacks, settle the refresh, then
  close HTTP and release the token file. Afterwards network operations raise
  ClientClosedError.
* **Reauth callback**: own task, no lock held, once per rejected token or
  unknown outcome (also one loaded from the token file, as long as those
  tokens are current — any new generation drops it). ``close()`` awaited in
  the callback does not cancel it; ``close()``/``logout()`` awaited in a
  callback that a running close/logout waits for return at once (logout:
  ``False``; during close ``logout()`` raises ClientClosedError).
"""

import asyncio
import contextvars
import hashlib
import inspect
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar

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
    AuthenticationError,
    ClientClosedError,
    ComdirectAPIError,
    NotFoundError,
    RateLimitError,
    RefreshOutcomeUnknownError,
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

ReauthCallback = Callable[[str], None | Awaitable[None]]
QueryValue = str | int | date | None

# Reasons passed to the reauth callback.
REASON_REFRESH_FAILED = "token_refresh_failed"
REASON_AUTOMATIC_REFRESH_FAILED = "automatic_refresh_failed"
REASON_REFRESH_OUTCOME_UNKNOWN = "refresh_outcome_unknown"

MAX_PAGE_SIZE = 500
# Hard limit for fetch_all_booked_transactions (500 000 rows at full pages).
MAX_PAGES = 1000
# Refresh retry policy (see module docstring).
_REFRESH_MAX_RETRIES = 2
_REFRESH_RETRY_BASE_DELAY = 1.0
_REFRESH_MAX_RETRY_DELAY = 30.0
# Shared retry block after a refresh failure that did not reach the server.
_LOOP_BACKOFF_INITIAL = 5.0
_LOOP_BACKOFF_MAX = 60.0
# Upper bound for a retry block (absurd Retry-After values, restored files).
_MAX_REFRESH_BLOCK = 86400.0
# Below this remaining lifetime the current access token is not used anymore.
_ACCESS_TOKEN_SAFETY_MARGIN = timedelta(seconds=5)
# Set inside reauth callback tasks: (client, logout epoch at scheduling time).
_reauth_origin: "contextvars.ContextVar[tuple[ComdirectClient, int] | None]" = (
    contextvars.ContextVar("comdirect_reauth_origin", default=None)
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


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


def _join_attrs(*parts: str | None) -> str | None:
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
    :param reauth_callback: called (sync, or returning an awaitable) with a
        reason when a new login is needed: ``"token_refresh_failed"`` /
        ``"automatic_refresh_failed"`` (refresh token rejected, tokens
        dropped) or ``"refresh_outcome_unknown"`` (tokens kept, see
        :class:`RefreshOutcomeUnknownError`). Runs in its own task.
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
        reauth_callback: ReauthCallback | None = None,
        token_refresh_threshold_seconds: int = 120,
        timeout_seconds: float = 30.0,
        token_storage_path: str | None = None,
        *,
        tan_status_callback: TanStatusCallback | None = None,
        tan_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
        tan_poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        allow_insecure_http: bool = False,
        http_client: httpx.AsyncClient | None = None,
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
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expiry: datetime | None = None
        self._token_lifetime: int | None = None
        # Every token change (login, refresh, drop, restore) starts a new
        # generation; refresh results are only applied to the generation
        # they were started for.
        self._token_generation = 0
        self._refresh_inflight: tuple[int, asyncio.Future[None]] | None = None
        # Generation whose last refresh had an unknown outcome (never resent
        # automatically) and the shared retry block (time.monotonic()).
        self._unknown_generation: int | None = None
        self._refresh_failures = 0
        self._refresh_not_before = 0.0
        self._refresh_block_error: ComdirectAPIError | None = None
        self._auth_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._reauth_tasks: set[asyncio.Future[None]] = set()
        self._pending_reauth: str | None = None  # runs once a loop is available
        self._wakeup: asyncio.Event | None = None
        # Lifecycle (see module docstring): the lock serializes logout with
        # starting/applying a login; every logout starts a new epoch.
        self._closed = False
        self._close_task: asyncio.Future[None] | None = None
        self._close_spared: asyncio.Future[None] | None = None  # callback that closed
        self._logout_active = False
        self._logout_epoch = 0
        self._lifecycle: asyncio.Lock | None = None

        # Lock before reading, so two instances never use one token file.
        # Before creating our HTTP client: a locked file must not leak one.
        self._token_storage.acquire_lock()
        try:
            self._owns_http_client = http_client is None
            self._http_client = http_client or httpx.AsyncClient(timeout=self.timeout_seconds)
            self._try_restore_tokens()
        except BaseException:
            self._token_storage.release_lock()
            raise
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
        invalidate them). Idempotent; concurrent calls share one cleanup and
        cancelling a caller does not abort it. A logout that already began
        finishes first (including its refresh and revoke); a refresh on the
        wire is awaited (at most ``timeout_seconds`` + 1 s, else it stays an
        unknown outcome) before the file is released. Called from a reauth
        callback, the callback is not cancelled; if a running close/logout
        waits for that callback, the call returns at once. Afterwards network
        operations raise :class:`ClientClosedError` (see the module docstring).
        """
        callback = self._current_callback_task()
        if self._close_task is None:
            self._closed = True
            self._notify_state_change()
            self._close_spared = callback  # a callback that closes is not cancelled
            self._close_task = asyncio.ensure_future(self._shutdown(spare=callback))
            self._close_task.add_done_callback(_consume_exception)
        if callback is not None and (callback is not self._close_spared or self._logout_active):
            # The running close()/logout() waits for this callback; waiting
            # here would wait for ourselves. The cleanup continues without us.
            return
        await asyncio.shield(self._close_task)

    async def _shutdown(self, *, spare: "asyncio.Future[None] | None") -> None:
        try:
            # A logout that already began finishes first (with its refresh and revoke).
            async with self._lifecycle_lock():
                callbacks = [t for t in self._reauth_tasks if t is not spare]
                await _cancel_and_wait(self._refresh_task, self._auth_task, *callbacks)
                await self._settle_refresh()
        finally:
            # From now on nothing touches the file (another client may own it).
            storage, self._token_storage = self._token_storage, TokenPersistence(None)
            try:
                if self._owns_http_client:
                    await self._http_client.aclose()
            finally:
                storage.release_lock()
                logger.info("ComdirectClient closed")

    async def logout(self) -> bool:
        """Revoke the tokens server-side (``DELETE /oauth/revoke``) and drop
        them locally, including the token file.

        Unlike :meth:`close`, this ends the comdirect session: the next use
        requires a full login with TAN. The client stays usable for a new
        :meth:`authenticate`. Logout is one exclusive step (see the module
        docstring): login, loop and reauth callbacks are cancelled, a refresh
        on the wire is awaited, so its rotated token is revoked, and an
        expired access token is refreshed first unless the last refresh had
        an unknown outcome.

        Returns ``True`` only if the server confirmed the revocation with
        ``200``/``204``; ``False`` if there were no (valid) tokens, the revoke
        failed or was answered otherwise (e.g. ``401``) — the refresh token
        may then still be valid server-side until it expires. Local state is
        cleared in every case, also on errors and cancellation. Raises
        :class:`TokenStorageError` if the token file cannot be deleted. A
        :meth:`close` that starts meanwhile waits for it. Called from a
        reauth callback while another logout runs, it returns ``False`` at
        once (that logout clears everything).
        """
        self._check_open()
        if self._logout_active and self._current_callback_task() is not None:
            # Called from a callback that the running logout waits for.
            logger.info("logout() from a reauth callback while logging out: already running")
            return False
        async with self._lifecycle_lock():
            self._check_open()
            self._logout_active = True
            self._logout_epoch += 1
            if self._reauth_epoch() is not None:
                _reauth_origin.set((self, self._logout_epoch))  # our own callback may log in
            # Captured and detached before the first await: a login requested
            # from now on is a new one that starts after this logout.
            tasks = (self._refresh_task, self._auth_task, *self._reauth_tasks)
            self._auth_task = None
            try:
                await _cancel_and_wait(*tasks)
                await self._settle_refresh()
                revoked = await self._revoke_current_tokens()
            except BaseException:
                self._drop_tokens()  # best effort; the original error wins
                raise
            finally:
                self._logout_active = False
            self._drop_tokens(raise_storage_errors=True)
        logger.info("Logged out (server confirmed: %s)", revoked)
        return revoked

    async def _revoke_current_tokens(self) -> bool:
        if self._access_token is None:
            return False
        if not self._access_token_usable() and self._unknown_generation != self._token_generation:
            # Revoking with an expired access token would only return 401.
            try:
                await self._refresh(self._token_generation, force=True, _logout=True)
            except ComdirectAPIError as e:
                logger.warning("Refresh before revoke failed (%s)", type(e).__name__)
        if self._access_token is None or not self._access_token_usable():
            logger.warning("No valid access token to revoke; tokens are only cleared locally")
            return False
        try:
            await http_api.oauth_revoke(self._ctx, access_token=self._access_token)
        except ComdirectAPIError as e:
            logger.warning("Token revoke not confirmed (%s)", type(e).__name__)
            return False
        return True

    async def _settle_refresh(self) -> None:
        """Wait for a refresh that is on the wire; cancel it after a bound."""
        inflight = self._refresh_inflight[1] if self._refresh_inflight else None
        if inflight is None or inflight.done():
            return
        await asyncio.wait({inflight}, timeout=self.timeout_seconds + 1.0)
        await _cancel_and_wait(inflight)

    def _lifecycle_lock(self) -> asyncio.Lock:
        # Created lazily so that a client constructed outside a running
        # event loop never touches one.
        if self._lifecycle is None:
            self._lifecycle = asyncio.Lock()
        return self._lifecycle

    # ------------------------------------------------------------------
    # Authentication state
    # ------------------------------------------------------------------

    def is_authenticated(self) -> bool:
        """Return True if tokens are loaded — even expired ones.

        The refresh token may still be valid, so this method is deliberately
        lenient. Use ``get_token_expiry`` to inspect the access token.
        """
        return self._access_token is not None and self._token_expiry is not None

    def get_token_expiry(self) -> datetime | None:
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
        caller does not abort the login (that caller gets ``CancelledError``);
        :meth:`close` and :meth:`logout` do — the waiting callers then get
        :class:`ClientClosedError` or :class:`AuthenticationError`. A failed
        login leaves existing tokens untouched and is never retried
        automatically. A login requested during :meth:`logout` starts after
        it.

        Raises :class:`AuthenticationError` without contacting the server if
        called from a reauth callback that was scheduled before a
        :meth:`logout` (unless that callback ran the logout itself), so a
        stale callback cannot undo a logout.
        """
        self._check_open()
        if self._reauth_epoch() not in (None, self._logout_epoch):
            raise AuthenticationError(
                "Not logging in from a reauth callback that was scheduled before logout()"
            )
        task = self._auth_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._run_authentication())
            task.add_done_callback(_consume_exception)
            self._auth_task = task
        else:
            logger.info("Authentication already in progress; waiting for it")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not task.cancelled() or current is None or current.cancelling():
                raise  # this caller was cancelled: a real cancellation
            # Only the shared login was cancelled — by close() or logout().
            if self._closed:
                raise ClientClosedError("Client closed during login") from None
            raise AuthenticationError("Login aborted by logout()") from None

    async def _run_authentication(self) -> None:
        async with self._lifecycle_lock():  # start only after a running logout
            self._check_open()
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
        async with self._lifecycle_lock():
            self._check_open()
            self._set_tokens(result)
        self._start_refresh_task()
        logger.info("Authentication successful")

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    async def refresh_token(self) -> bool:
        """Refresh the access + refresh tokens now. Returns True on success.

        Returns False if there is no refresh token, if it was rejected (tokens
        are dropped, the reauth callback runs), during a retry block or on any
        other failure (tokens kept). Raises :class:`ClientClosedError` after
        :meth:`close` and :class:`TokenStorageError` if the token file cannot
        be written before sending (nothing is sent; this also starts a retry
        block). Unlike the automatic refresh, this *does* resend the
        refresh token after an unknown outcome (also one loaded from the token
        file); if the server had rotated it, that is a rejection.
        """
        self._check_open()
        if not self._refresh_token:
            logger.error("No refresh token available")
            return False
        try:
            await self._refresh(self._token_generation, force=True, resend_unknown=True)
        except (ClientClosedError, TokenStorageError):
            raise
        except ComdirectAPIError as e:
            logger.warning("Token refresh failed: %s", type(e).__name__)
            return False
        return True

    async def _refresh(
        self,
        observed_generation: int,
        *,
        force: bool = False,
        reason: str = REASON_REFRESH_FAILED,
        resend_unknown: bool = False,
        _logout: bool = False,
    ) -> None:
        """Single-flight refresh for the token generation the caller saw.

        Sends nothing if the tokens changed since (someone else refreshed or
        logged in), during a logout (except its own refresh), after an
        unknown outcome (unless ``resend_unknown``) or during a retry block.
        """
        self._check_open(for_logout=_logout)
        if self._logout_active and not _logout:
            raise TokenExpiredError("Logout in progress")
        if self._token_generation != observed_generation:
            if self._access_token is None:
                raise TokenExpiredError("Not authenticated")
            return
        if not force and not self._needs_refresh():
            return
        inflight = self._refresh_inflight
        if inflight is None or inflight[1].done() or inflight[0] != observed_generation:
            refresh_token = self._refresh_token
            if refresh_token is None:
                raise TokenExpiredError("No refresh token available")
            if self._unknown_generation == observed_generation and not resend_unknown:
                raise RefreshOutcomeUnknownError(
                    "The last token refresh had an unknown outcome; the refresh token is "
                    "not resent automatically (call refresh_token() or authenticate())"
                )
            self._raise_if_refresh_blocked()
            # Generation and token are captured now and re-checked right
            # before sending, so a refresh scheduled for replaced tokens can
            # never send the new refresh token a second time.
            task = asyncio.ensure_future(
                self._do_refresh(observed_generation, refresh_token, reason, _logout)
            )
            task.add_done_callback(_consume_exception)
            inflight = self._refresh_inflight = (observed_generation, task)
        await asyncio.shield(inflight[1])

    async def _do_refresh(
        self, generation: int, refresh_token: str, reason: str, for_logout: bool
    ) -> None:
        if self._token_generation != generation:
            logger.debug("Refresh skipped: tokens were replaced before it started")
            return
        self._check_open(for_logout=for_logout)
        was_unknown = self._unknown_generation == generation
        self._write_ahead(generation, was_unknown)
        logger.info("Refreshing token")
        try:
            tokens = await self._call_refresh_with_retry(generation, refresh_token, for_logout)
        except TokenExpiredError:
            if self._token_generation != generation:
                # A login/refresh replaced the tokens meanwhile — keep them.
                logger.info("Refresh token rejected, but tokens were replaced meanwhile")
                return
            logger.warning("Refresh token rejected; a new login is required")
            self._drop_tokens()
            self._schedule_reauth(reason)
            raise
        except RefreshOutcomeUnknownError as e:
            if self._token_generation == generation:  # already saved by the write-ahead
                logger.warning("%s", e)
                self._notify_state_change()
                self._schedule_reauth(REASON_REFRESH_OUTCOME_UNKNOWN)
            raise
        except ComdirectAPIError as e:
            # Not sent (or refused): withdraw the write-ahead mark. Unexpected
            # errors keep it — then the outcome is unknown.
            if self._token_generation == generation:
                self._unknown_generation = generation if was_unknown else None
                if isinstance(e, ClientClosedError):
                    self._refresh_state_changed()
                else:
                    self._block_refresh(e)
            raise
        if self._token_generation != generation:
            logger.info("Refresh result discarded: tokens were replaced meanwhile")
            return
        assert tokens is not None and tokens.refresh_token is not None
        self._set_tokens(
            AuthResult(
                access_token=tokens.access_token,
                refresh_token=tokens.refresh_token,
                expires_in=tokens.expires_in,
            )
        )
        self._start_refresh_task()
        logger.info("Token refreshed, expires in %ds", tokens.expires_in)

    def _write_ahead(self, generation: int, was_unknown: bool) -> None:
        """Persist "outcome unknown" before the refresh token is sent, so a
        crash or kill mid-refresh is recognized after a restart. If the file
        cannot be written, nothing is sent (:class:`TokenStorageError`, and
        a retry block against a hot loop)."""
        self._unknown_generation = generation
        try:
            self._save_tokens_to_storage(raise_errors=True)
        except TokenStorageError as e:
            self._unknown_generation = generation if was_unknown else None
            logger.error("Token refresh not sent: the token file cannot be written")
            self._block_refresh(e)
            raise

    async def _call_refresh_with_retry(
        self, generation: int, refresh_token: str, for_logout: bool
    ) -> http_api.TokenResponse | None:
        """Send the refresh; repeat only failures that cannot have reached the
        server (connect errors, ``429``); ``None`` if newer tokens arrived
        meanwhile. Whatever may have been processed — also an abort by
        ``close()``/``logout()`` on the wire, whose cancellation becomes this
        error so waiting callers get a result — raises
        :class:`RefreshOutcomeUnknownError`."""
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
            except asyncio.CancelledError:
                raise _outcome_unknown("aborted while on the wire") from None
            except RateLimitError as e:
                wait = e.retry_after if e.retry_after is not None else delay
                error: ComdirectAPIError = e
            except TransportError as e:
                if e.request_sent:
                    raise _outcome_unknown(type(e).__name__, e) from e
                wait, error = delay, e
            except (ServerError, ResponseFormatError) as e:
                raise _outcome_unknown(type(e).__name__, e) from e
            except TokenExpiredError:
                raise
            except ComdirectAPIError as e:
                if e.status_code == 408:
                    raise _outcome_unknown(type(e).__name__, e) from e
                raise
            if attempt >= _REFRESH_MAX_RETRIES or wait > _REFRESH_MAX_RETRY_DELAY:
                raise error
            attempt += 1
            logger.warning(
                "Token refresh not sent (%s); retry %d in %.1fs",
                type(error).__name__,
                attempt,
                wait,
            )
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise error from None  # aborted between attempts: nothing more was sent
            delay *= 2
            if self._token_generation != generation:
                return None
            self._check_open(for_logout=for_logout)

    def _block_refresh(self, error: ComdirectAPIError) -> None:
        """Shared retry block after a failure that did not reach (or was
        refused by) the server: nobody — request path, ``refresh_token()``
        or the background loop — sends before the not-before time."""
        self._refresh_failures += 1
        exponent = min(self._refresh_failures - 1, 16)  # 2**n must not overflow a float
        backoff = min(_LOOP_BACKOFF_INITIAL * 2**exponent, _LOOP_BACKOFF_MAX)
        if isinstance(error, RateLimitError) and error.retry_after is not None:
            backoff = max(backoff, min(error.retry_after, _MAX_REFRESH_BLOCK))
        self._refresh_not_before = time.monotonic() + backoff
        self._refresh_block_error = error
        self._refresh_state_changed()
        logger.warning(
            "Token refresh failed (%s); next attempt in %.0fs", type(error).__name__, backoff
        )

    def _raise_if_refresh_blocked(self) -> None:
        remaining = self._refresh_not_before - time.monotonic()
        if remaining <= 0:
            return
        error = self._refresh_block_error
        message = f"Token refresh paused after a failure; next attempt in {remaining:.0f}s"
        if error is None or isinstance(error, RateLimitError):  # None: block from the file
            raise RateLimitError(
                message, retry_after=remaining, messages=error.messages if error else None
            )
        if isinstance(error, TransportError):
            raise TransportError(message, request_sent=False)
        raise type(error)(message, status_code=error.status_code, messages=error.messages)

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
        """Refresh ahead of expiry; failures are tolerated while the access
        token is still valid."""
        self._check_open()
        if not self.is_authenticated():
            raise TokenExpiredError("Not authenticated")
        self._start_refresh_task()
        if not self._needs_refresh():
            return
        logger.debug("Token near expiry — refreshing before request")
        try:
            await self._refresh(self._token_generation)
        except (TokenExpiredError, ClientClosedError):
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
        The client must still be open right before each send — also after
        a refresh that ``close()`` waited for.
        """

        async def send() -> T:
            self._check_open()
            return await call(self._require_access_token())

        await self._ensure_fresh_token()
        generation = self._token_generation
        try:
            return await send()
        except TokenExpiredError as e:
            if e.status_code != 401:
                raise
            logger.info("API answered 401; refreshing the token once and retrying")
        await self._refresh(generation, force=True)
        try:
            return await send()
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
        params: dict[str, str] | None = None,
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
        params: dict[str, str] | None = None,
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
        without_attributes: str | None = None,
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
        transaction_state: str | None = None,
        transaction_direction: str | None = None,
        paging_first: int | None = None,
        with_attributes: bool = True,
        without_attributes: str | None = None,
        *,
        min_booking_date: str | date | None = None,
        max_booking_date: str | date | None = None,
        paging_count: int | None = MAX_PAGE_SIZE,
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
        transaction_state: str | None,
        transaction_direction: str | None,
        paging_first: int | None,
        with_attributes: bool,
        without_attributes: str | None,
        min_booking_date: str | date | None,
        max_booking_date: str | date | None,
        paging_count: int | None,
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
        min_booking_date: str | date = "2000-01-01",
        transaction_direction: str | None = None,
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
            for tx, row in zip(page, raw_rows, strict=True):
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
        without_attributes: str | None = None,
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
        wkn: str | None = None,
        isin: str | None = None,
        instrument_id: str | None = None,
        booking_status: str | None = None,  # BOOKED / NOTBOOKED / BOTH
        transaction_direction: str | None = None,  # IN / OUT
        transaction_type: str | None = None,  # BUY / SELL / TRANSFER_IN / TRANSFER_OUT
        min_booking_date: str | date | None = None,
        max_booking_date: str | date | None = None,
        min_transaction_value: str | None = None,
        max_transaction_value: str | None = None,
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
        order_status: str | None = None,
        venue_id: str | None = None,
        order_type: str | None = None,
        side: str | None = None,
        isin: str | None = None,
        wkn: str | None = None,
        instrument_id: str | None = None,
        min_creation_timestamp: str | None = None,
        max_creation_timestamp: str | None = None,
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
        with_attributes: str | None = None,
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
        min_document_date: str | date | None = None,
        max_document_date: str | date | None = None,
        paging_count: int | None = None,
        paging_first: int | None = None,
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
        product_type: str | None = None,
        client_connection_type: str | None = None,
        target_client_id: str | None = None,
        without_attributes: str | None = None,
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
        # Compute everything that can fail before touching the state.
        expiry = _utc_now() + timedelta(seconds=result.expires_in)
        self._access_token = result.access_token
        self._refresh_token = result.refresh_token
        self._token_expiry = expiry
        self._token_lifetime = result.expires_in
        self._new_generation()
        self._save_tokens_to_storage()

    def _drop_tokens(self, *, raise_storage_errors: bool = False) -> None:
        """Drop tokens from memory (always) and the token file (a delete
        failure is logged, or raised with ``raise_storage_errors``)."""
        self._access_token = None
        self._refresh_token = None
        self._token_expiry = None
        self._token_lifetime = None
        self._new_generation()
        try:
            self._token_storage.clear_tokens()
        except TokenStorageError as e:
            if raise_storage_errors:
                raise
            logger.error("Failed to delete the token file: %s", type(e).__name__)
        logger.debug("Tokens cleared (memory + storage)")

    def _new_generation(self) -> None:
        """New token set: forget per-token refresh state (also a reauth job
        loaded from the token file), wake the loop."""
        self._token_generation += 1
        self._unknown_generation = None
        self._pending_reauth = None
        self._refresh_failures = 0
        self._refresh_not_before = 0.0
        self._refresh_block_error = None
        self._notify_state_change()

    def _refresh_state_changed(self) -> None:
        """Unknown outcome or retry block changed: persist it, wake the loop."""
        self._save_tokens_to_storage()
        self._notify_state_change()

    def _check_open(self, *, for_logout: bool = False) -> None:
        """Raise after close() began — except for the refresh of a logout
        that already began (close() waits for it)."""
        if self._closed and not (for_logout and self._logout_active):
            raise ClientClosedError("Client is closed")

    def _require_access_token(self) -> str:
        if self._access_token is None:
            raise TokenExpiredError("Not authenticated")
        return self._access_token

    def _save_tokens_to_storage(self, *, raise_errors: bool = False) -> None:
        if not (self._access_token and self._refresh_token and self._token_expiry):
            return
        blocked_for = self._refresh_not_before - time.monotonic()
        try:
            self._token_storage.save_tokens(
                self._access_token,
                self._refresh_token,
                self._token_expiry,
                token_lifetime=self._token_lifetime,
                refresh_outcome_unknown=self._unknown_generation == self._token_generation,
                refresh_not_before=(
                    _utc_now() + timedelta(seconds=blocked_for) if blocked_for > 0 else None
                ),
            )
        except TokenStorageError as e:
            if raise_errors:
                raise
            logger.warning("Failed to save tokens to storage: %s", e)

    def _try_restore_tokens(self) -> None:
        """Best-effort restore on construction. Loop and a stored unknown
        outcome's reauth callback start with the first ``async with``/call."""
        storage = self._token_storage
        try:
            tokens = storage.load_tokens()
        except TokenStorageError as e:
            logger.warning("Failed to restore tokens from storage: %s", e)
            return
        if not tokens:
            return
        self._access_token, self._refresh_token, self._token_expiry = tokens
        self._token_lifetime = storage.last_token_lifetime
        self._new_generation()
        blocked_for = capped = 0.0
        if storage.last_refresh_not_before is not None:
            blocked_for = (storage.last_refresh_not_before - _utc_now()).total_seconds()
            capped = min(max(blocked_for, 0.0), _MAX_REFRESH_BLOCK)
            self._refresh_not_before = time.monotonic() + capped
        if storage.last_refresh_outcome_unknown:
            self._unknown_generation = self._token_generation
            self._pending_reauth = REASON_REFRESH_OUTCOME_UNKNOWN
        if capped < blocked_for:
            self._save_tokens_to_storage()  # keep the capped end absolute across restarts
        logger.info("Tokens restored from storage")

    # ------------------------------------------------------------------
    # Background refresh loop
    # ------------------------------------------------------------------

    def _notify_state_change(self) -> None:
        """Wake the background loop so it re-reads expiry and refresh state."""
        if self._wakeup is not None:
            self._wakeup.set()

    def _start_refresh_task(self) -> None:
        if self._closed or self._logout_active:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("No running event loop; background refresh starts later")
            return
        if self._pending_reauth is not None:
            reason, self._pending_reauth = self._pending_reauth, None
            self._schedule_reauth(reason)
        if self._refresh_task and not self._refresh_task.done():
            return
        self._refresh_task = loop.create_task(self._refresh_loop())
        logger.debug("Token refresh task started")

    async def _stop_refresh_task(self) -> None:
        task, self._refresh_task = self._refresh_task, None
        await _cancel_and_wait(task)

    def _loop_delay(self) -> float | None:
        """Seconds until the loop should refresh; ``None`` = wait for a change."""
        if self._refresh_token is None or self._token_expiry is None:
            return None  # nothing to refresh until a login
        if self._unknown_generation == self._token_generation:
            return None  # never resend automatically after an unknown outcome
        return max(self._seconds_until_refresh(), self._refresh_not_before - time.monotonic(), 0.0)

    async def _refresh_loop(self) -> None:
        """Sleep until the token is close to expiry, refresh, repeat — until
        close()/logout(). Token changes, retry blocks and unknown outcomes
        wake it; without tokens or after an unknown outcome it only waits."""
        if self._wakeup is None:
            self._wakeup = asyncio.Event()
        wakeup = self._wakeup
        while not self._closed:
            wakeup.clear()
            generation = self._token_generation
            delay = self._loop_delay()
            if delay is None or delay > 0:
                timeout = None if delay is None else min(delay, 3600.0)
                try:
                    # Not asyncio.wait_for: on Python 3.11 it loses the
                    # cancellation from close()/logout() if the wakeup fires
                    # in the same iteration. asyncio.timeout() runs the wait
                    # in this task, so a cancellation always arrives.
                    async with asyncio.timeout(timeout):
                        await wakeup.wait()
                except TimeoutError:
                    pass
                continue
            try:
                await self._refresh(generation, reason=REASON_AUTOMATIC_REFRESH_FAILED)
            except ClientClosedError:
                return
            except Exception as e:  # noqa: BLE001 — the loop must not die
                logger.warning("Automatic token refresh failed (%s)", type(e).__name__)
                if not isinstance(e, ComdirectAPIError):
                    # Unexpected error without refresh state: avoid a hot loop.
                    await asyncio.sleep(_LOOP_BACKOFF_MAX)

    # ------------------------------------------------------------------
    # Reauth callback
    # ------------------------------------------------------------------

    def _schedule_reauth(self, reason: str) -> None:
        """Run the reauth callback once, in its own task without a lock held
        (it may call :meth:`authenticate`; failing callers do not wait for
        it). Suppressed during logout/after close; the task remembers the
        logout epoch, so it cannot log in again after a later logout."""
        if self._closed or self._logout_active:
            return
        logger.warning("Reauthentication required — reason: %s", reason)
        callback = self.reauth_callback
        if callback is None:
            logger.warning("Reauth required but no callback registered")
            return
        origin = (self, self._logout_epoch)
        task = asyncio.ensure_future(_invoke_reauth_callback(callback, reason, origin))
        self._reauth_tasks.add(task)
        task.add_done_callback(self._reauth_tasks.discard)

    def _current_callback_task(self) -> "asyncio.Future[None] | None":
        """The reauth callback task of this client we are running in, if any
        (``close()``/``logout()`` awaited directly by the callback)."""
        try:
            task = asyncio.current_task()
        except RuntimeError:  # pragma: no cover - no running loop
            return None
        return task if task in self._reauth_tasks else None

    def _reauth_epoch(self) -> int | None:
        """Logout epoch of our reauth callback running in this task, if any."""
        origin = _reauth_origin.get()
        return origin[1] if origin is not None and origin[0] is self else None


async def _invoke_reauth_callback(
    callback: ReauthCallback, reason: str, origin: "tuple[ComdirectClient, int]"
) -> None:
    """Call the user-supplied reauth callback (sync, or returning any awaitable)."""
    _reauth_origin.set(origin)  # task-local: marks logins from this callback
    try:
        result = callback(reason)
        if inspect.isawaitable(result):
            await result
    except Exception as e:  # noqa: BLE001 — user code shouldn't break the client
        logger.error("Error in reauth callback: %s", type(e).__name__)


def _outcome_unknown(
    cause: str, error: ComdirectAPIError | None = None
) -> RefreshOutcomeUnknownError:
    return RefreshOutcomeUnknownError(
        f"Token refresh outcome unknown ({cause}); the refresh token may have been rotated "
        "and is not resent automatically",
        status_code=error.status_code if error else None,
        messages=error.messages if error else None,
    )


async def _cancel_and_wait(*tasks: "asyncio.Future[Any] | None") -> None:
    """Cancel ``tasks`` (except the current one) and wait until they are
    done, without raising their results (or CancelledError) into the caller."""
    current = asyncio.current_task()
    pending = {t for t in tasks if t is not None and not t.done() and t is not current}
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending)


def _consume_exception(future: "asyncio.Future[Any]") -> None:
    """Mark a background future's exception as retrieved (avoids noisy
    'exception was never retrieved' warnings when all waiters cancelled)."""
    if not future.cancelled():
        future.exception()


__all__ = ["ComdirectClient", "ReauthCallback"]
