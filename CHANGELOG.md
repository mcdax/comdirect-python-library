# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[Semantic Versioning](https://semver.org/) (pre-1.0: minor releases may break).

## [Unreleased]

### Changed

- `httpx` 0.29 is now allowed (supported range: 0.27–0.29).

## [0.2.0] — 2026-12-13

First release after 0.1.0. Compared with the published 0.1.0 wheel:

### Migrating from 0.1.0

- **Python**: 3.11 or newer is required; 0.1.0 supported 3.9. Python 3.9
  and 3.10 are end of life (October 2025 / October 2026).
- **Token file**: files written by 0.1.x are ignored → the first start needs
  **one new push-TAN**, then the file is rewritten in the new format.
- **Datetimes**: `get_token_expiry()` returned a *naive local* time in 0.1.0
  (`datetime.now() + expires_in`); it is now **UTC-aware**. Comparing it with
  a naive `datetime.now()` raises `TypeError` — use
  `datetime.now(timezone.utc)`. Model timestamps are UTC-aware too.
- **Reauth callback**: the reason `"api_request_unauthorized"` (0.1.0: a
  request got `401` and the refresh failed) no longer exists — that case now
  reports `"token_refresh_failed"`. 0.1.0 called the callback without awaiting a
  returned coroutine; it is now awaited (any awaitable) in its own task, and
  the failing request no longer waits for it. Awaiting `close()`/`logout()`
  inside the callback raises `RuntimeError`; schedule them with
  `asyncio.create_task()`.
- **Dependencies**: 0.1.0 declared `pydantic>=2,<3` without using it; 0.2.0
  depends on `httpx` (0.27–0.28) only. Declare `pydantic` yourself if your
  application relied on it being installed transitively.
- **Exceptions**: `TokenStorageError` derived from `Exception` in 0.1.0 and
  now from `ComdirectAPIError` (an `except ComdirectAPIError` now also
  catches storage errors). `NetworkTimeoutError` is a `TransportError`,
  `AccountNotFoundError` a `NotFoundError` (both still `ComdirectAPIError`).
  Responses 0.1.0 did not map surfaced as raw `httpx` exceptions; now:

  | Situation | 0.1.0 | 0.2.0 |
  |---|---|---|
  | API `401` | refresh + retry; refresh failure → tokens cleared, callback `"api_request_unauthorized"`, `TokenExpiredError` | one coordinated refresh + one retry; second `401` → `TokenExpiredError`, tokens kept |
  | API `404` | transactions: `AccountNotFoundError`; others: `httpx.HTTPStatusError` | `AccountNotFoundError` (account endpoints) / `NotFoundError` |
  | API `422` | `ValidationError` | `ValidationError` with `BusinessMessage`s |
  | API other `4xx` (`403`, `406`, ...) | `httpx.HTTPStatusError` | `ValidationError` |
  | API `429` | `httpx.HTTPStatusError` | `RateLimitError` (`retry_after`) |
  | API `500` / other `5xx` | `ServerError` / `httpx.HTTPStatusError` | `ServerError` |
  | `3xx`, unexpected `2xx`, non-JSON or malformed body | `httpx.HTTPStatusError` / treated as success / `KeyError`, `JSONDecodeError` | `ResponseFormatError` |
  | timeout | `NetworkTimeoutError` | `NetworkTimeoutError` (`request_sent` tells whether it was sent) |
  | other transport/`httpx` errors | raw `httpx` exception | `TransportError`; undecodable body (broken gzip) → `ResponseFormatError` |
  | login: `401` password grant / other `4xx` | `AuthenticationError` | `AuthenticationError` (step 4b: `SessionActivationError`) |
  | login: `429` / `5xx` | `AuthenticationError` | `RateLimitError` / `ServerError` |
  | refresh `401` | tokens cleared, callback `"token_refresh_failed"` | `invalid_token`/no code → same; `invalid_client` etc. → `AuthenticationError`, tokens kept |
  | refresh `400 invalid_grant` / `invalid_token` | `refresh_token()` → `False`, tokens kept (background loop then cleared them and stopped) | tokens cleared, callback, `TokenExpiredError` |
  | refresh timeout / `5xx` / `408` / malformed or undecodable `200` | `False`; background loop cleared the tokens, called `"automatic_refresh_failed"` and stopped | retried twice with the same refresh token (a processed first attempt then gets `invalid_grant` → tokens cleared, callback); after that the error is raised, tokens kept, refreshes pause |
  | refresh connect error | raw `httpx.ConnectError` (background loop retried every 10 s) | same as timeout |
  | refresh `429` | `False`; background loop cleared the tokens and stopped | same as timeout, honouring `Retry-After` |
  | network operation after `close()` | not checked | `ClientClosedError` |

### ⚠️ Breaking / behaviour changes

- **Token file format changed (version 2).** Token files are now versioned
  and bound to `client_id`, username and API origin. Files written by 0.1.x
  (or for other credentials/origins) are **ignored** with an info log.
- Token files with group/other permissions, another owner, or a symlink at
  the path are no longer loaded (warning → new login, which rewrites the file
  with `0600`). A FIFO/special file at the token or lock path is rejected.
  A relative `token_storage_path` is resolved once at construction.
- One token file can only be used by one client at a time: the client holds
  an exclusive lock on `<file>.lock` until `close()`; a second user gets
  `TokenStorageLockedError` at construction.
- `base_url` must use `https`; plain `http` needs `allow_insecure_http=True`.
  User info, query strings and fragments in `base_url` are rejected.
- Timing parameters are validated (`ValueError` for e.g.
  `token_refresh_threshold_seconds=0`, or a poll interval that is not
  shorter than the TAN timeout).
- The TAN timeout is a hard deadline for the polling phase: a running poll
  is cancelled when it expires and a later approval is not accepted.
- `get_transactions()` now sends `paging-count=500` by default (0.1.0 sent
  none → server default of 20 rows). Pass `paging_count=None` for the old
  behaviour.
- A failed `authenticate()` no longer clears existing tokens.
- Refresh failures are classified (see the table): only a rejected refresh
  token drops the tokens. Transient failures are retried twice with backoff
  (`Retry-After` honoured) — resending is safe, comdirect answers a reused
  refresh token with `400 invalid_grant` and locks nothing else (verified
  live 2026-12-13). Afterwards refreshes pause for all callers and the
  background loop (in memory, 5-60 s or `Retry-After`, at most 24 h).
- `logout()` returns `True` only when the server confirms with `200`/`204`
  (a `401` is no confirmation); it raises `TokenStorageError` if the token
  file cannot be deleted (local memory is cleared anyway).
- After `close()` began, network operations (API calls, `authenticate()`,
  `refresh_token()`, `logout()`) raise `ClientClosedError`; it is also
  checked right before each request is sent.
- In the token file a `token_expiry` outside 1970–9000 makes the file
  corrupt (fresh login), a `token_lifetime` outside 1–86400 s is dropped;
  unknown fields are ignored. Saving it is best effort: a failure is logged
  and the client keeps working in memory.
- `close()`/`logout()` wait at most `timeout_seconds` + 1 s for a refresh on
  the wire, then abort it. `logout()` revokes only with a valid access token
  (refreshing an expired one first); otherwise it only clears locally and
  returns `False`.
- `logout()` cancels running reauth callbacks; a callback scheduled before a
  `logout()` that calls `authenticate()` gets `AuthenticationError`. A login requested during `logout()` is a new
  login that starts after it (it never joins the cancelled one).
- `close()` runs as one shielded cleanup: concurrent calls wait for the same
  one, cancelling a caller no longer releases the token file early. A
  `logout()` that already began finishes first, including its refresh and
  revoke.
- A refresh answered with `400 invalid_token` drops the tokens like
  `invalid_grant` (`403` still does not).
- `ParsedRemittance` `repr()` hides the Buchungstext and the references.
- `fetch_all_booked_transactions()` raises `ResponseFormatError` when the
  server returns a page for another offset, a page brings no new rows or the
  page limit is reached (no silently incomplete lists).
- Malformed list items raise `ResponseFormatError` instead of
  `KeyError`/`decimal.InvalidOperation`; non-finite amounts are rejected.
- Document downloads never return JSON bodies, even with `accept="*/*"`.
- Auth responses are validated: `expires_in` must be an integer in
  1–86400 s, the challenge/activation answers must belong to our session and
  activation must report `sessionTanActive: true`.
- Redirects, unexpected `2xx` statuses and non-JSON or malformed bodies raise
  `ResponseFormatError` instead of being treated as success.
- `AccountBalance.account` is `Optional[Account]` (it is `None` with
  `with_attributes=False`; 0.1.0 crashed with `KeyError`).
- An invalid `bookingDate` now yields `None` instead of raising `ValueError`.
- Model `repr()`s mask identifiers and hide personal data (attributes keep
  the full values).
- Session id is a 32-character hex string (`uuid4().hex`, PDF §1.2.2) and
  request ids are unique per session.

### Added

- Brokerage (depots, positions, depot transactions, orders, instruments),
  messages (PostBox list + document download) and reports (`allbalances`)
  read endpoints.
- `fetch_all_booked_transactions()` — walks every booked transaction using
  `paging.matches` and `paging.index`, de-duplicates by reference (rows
  without reference by content) and cannot loop forever.
- Keyword-only `min_booking_date`, `max_booking_date`, `paging_count` on
  `get_transactions()` (positional parameters unchanged from 0.1.0).
- Keyword-only constructor parameters `tan_status_callback`,
  `tan_timeout_seconds`, `tan_poll_interval_seconds`, `allow_insecure_http`,
  `http_client`.
- `logout()` — revokes the tokens via `DELETE /oauth/revoke` and deletes
  them locally.
- Exceptions: `TransportError` (base of `NetworkTimeoutError`),
  `RateLimitError` (`retry_after`), `ClientClosedError`, `ResponseFormatError`, `NotFoundError` (base of
  `AccountNotFoundError`), `TokenStorageLockedError`; every library exception
  carries `status_code` and structured `BusinessMessage`s.
- Typed dates in brokerage models (timestamps normalized to UTC),
  `Order.subOrders`, instrument
  `staticData`/`orderDimensions`/`fundsDistribution`/`derivativeData`,
  `.raw` source dicts, `Transaction.valuta_date`.
- `py.typed` marker; `__version__` read from package metadata.

### Fixed

- The login requests push-TAN explicitly (`x-once-authentication-info:
  {"typ":"P_TAN_PUSH"}` on the first validate call; verified against the
  live API on 2026-12-13). Before, comdirect created a challenge of the preferred method
  (e.g. photoTAN) that the library could not answer, while it still counted
  towards the lock after five challenges. If another method is returned
  anyway, `AuthenticationError` says to set push-TAN as the preferred method
  in the comdirect app; nothing is polled and no `"requested"` status is
  reported.
- A caller of `authenticate()` whose shared login is aborted by `logout()` /
  `close()` gets `AuthenticationError("Login aborted by logout()")` /
  `ClientClosedError` instead of a bare `CancelledError` (which now only
  means the caller itself was cancelled).
- A client whose token file is locked by another instance
  (`TokenStorageLockedError`) no longer leaves an unclosed `httpx.AsyncClient`
  behind; the file lock is taken before the HTTP client is created. A
  caller-supplied `http_client` is never touched.
- An `async` `tan_status_callback` (or any callback returning an awaitable)
  is now awaited; before, the coroutine was created but never run.
- Token file writes use a unique `mkstemp` temp file (`0600`), `fsync` and
  `os.replace` — no predictable `.tmp` name that could be pre-created as a
  symlink. Reads cannot block on a FIFO.
- The directory is `fsync`-ed after the rename (best effort).
- `logout()`/`close()` no longer hang on Python 3.11 when the cancelled
  background loop was woken, or a TAN poll answered, in the same moment:
  `asyncio.wait_for` there loses the cancellation (fixed in 3.12); the
  library uses `asyncio.timeout()` instead.
- `401` responses trigger exactly one coordinated refresh and one retry.
- Concurrent requests share a single refresh; a refresh scheduled for tokens
  that a login replaced meanwhile sends nothing, and its result is never
  applied to newer tokens. A request whose access token was invalidated by a
  concurrent refresh (comdirect invalidates all older access tokens) is
  repeated with the new token without another refresh.
- The reauth callback runs exactly once per rejected refresh token and can
  no longer delete tokens obtained afterwards.
- Concurrent `authenticate()` calls share one login (one TAN).
- `logout()` is serialized with login and refresh: it awaits a running
  refresh and revokes the newest token, refreshes an expired access token
  before revoking, clears local state even when cancelled, and a login
  started meanwhile survives it.
- `close()` awaits a refresh already on the wire (bounded) so the rotated
  token is saved before the file lock is released — also when the caller of
  `close()` is cancelled; nothing touches the file afterwards.
- The retry backoff no longer overflows after many failures, and absurd
  `Retry-After` values are capped.
- The TAN deadline also holds when a poll blocks the event loop past it.
- The background refresh starts after restoring tokens and after explicit
  refreshes, keeps running after a rejected token or a re-login from the
  reauth callback, and wakes up when the token expiry changes.
- Push-TAN polling evaluates non-200 answers, honours `Retry-After`, enforces
  the TAN deadline and only follows same-origin polling links.
- Server-supplied values (OAuth error codes, TAN types/statuses, content
  types, instrument lookups) are no longer echoed into exception messages.
- Brokerage filters use the Swagger names `isin`/`wkn` (were `ISIN`/`WKN`).
- IDs are percent-encoded in URL paths; identifiers are masked in logs.

### Changed

- Packaging uses PEP 621 metadata (Poetry 2.5.3 lock), supports Python
  3.11–3.14 and `httpx` 0.27–0.28; the unused `pydantic` dependency is gone.
- CI: SHA-pinned actions, Python 3.11–3.14 matrix, coverage gate (85 %),
  wheel install smoke test; Dependabot for pip/Poetry and GitHub Actions.

## [0.1.0] — 2025-11-12

Initial release on PyPI: OAuth2 + push-TAN login, automatic token refresh,
account balances and transactions, optional token persistence.
