# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[Semantic Versioning](https://semver.org/) (pre-1.0: minor releases may break).

## [0.2.0] — unreleased

First release after 0.1.0. Compared with the published 0.1.0 wheel:

### ⚠️ Breaking / behaviour changes

- **Token file format changed (version 2).** Token files are now versioned
  and bound to `client_id`, username and API origin. Files written by 0.1.x
  (or for other credentials/origins) are **ignored** with an info log, so the
  first start after upgrading needs **one new push-TAN**; the file is then
  rewritten in the new format.
- Token files with group/other permissions, another owner, or a symlink at
  the path are no longer loaded (warning → new login, which rewrites the file
  with `0600`).
- One token file can only be used by one client at a time: the client holds
  an exclusive lock on `<file>.lock` until `close()`; a second user gets
  `TokenStorageLockedError` at construction.
- `base_url` must use `https`; plain `http` needs `allow_insecure_http=True`.
  User info, query strings and fragments in `base_url` are rejected.
- Timing parameters are validated (`ValueError` for e.g.
  `token_refresh_threshold_seconds=0` or a poll interval longer than the TAN
  timeout).
- `get_transactions()` now sends `paging-count=500` by default (0.1.0 sent
  none → server default of 20 rows). Pass `paging_count=None` for the old
  behaviour.
- A failed `authenticate()` no longer clears existing tokens.
- Transient refresh failures (timeouts, connection errors, `429`, `5xx`) no
  longer delete the tokens or call the reauth callback; only a rejected
  refresh token does. In that case requests raise the transport/server error
  instead of `TokenExpiredError` once the access token has expired.
- Auth-flow `429`/`5xx` responses raise `RateLimitError` / `ServerError`
  (previously `AuthenticationError`); transport failures other than timeouts
  raise `TransportError` instead of a raw `httpx` exception.
- Redirects, unexpected `2xx` statuses and non-JSON or malformed bodies raise
  `ResponseFormatError` instead of being treated as success or surfacing as
  `KeyError`/`JSONDecodeError`.
- `AccountBalance.account` is `Optional[Account]` (it is `None` with
  `with_attributes=False`; 0.1.0 crashed with `KeyError`).
- An invalid `bookingDate` now yields `None` instead of raising `ValueError`.
- Session id is a 32-character hex string (`uuid4().hex`, PDF §1.2.2) and
  request ids are unique per session.

### Added

- Brokerage (depots, positions, depot transactions, orders, instruments),
  messages (PostBox list + document download) and reports (`allbalances`)
  read endpoints.
- `fetch_all_booked_transactions()` — walks every booked transaction using
  `paging.matches`, de-duplicates by reference and cannot loop forever.
- Keyword-only `min_booking_date`, `max_booking_date`, `paging_count` on
  `get_transactions()` (positional parameters unchanged from 0.1.0).
- Keyword-only constructor parameters `tan_status_callback`,
  `tan_timeout_seconds`, `tan_poll_interval_seconds`, `allow_insecure_http`,
  `http_client`.
- `logout()` — revokes the tokens via `DELETE /oauth/revoke` and deletes
  them locally.
- Exceptions: `TransportError` (base of `NetworkTimeoutError`),
  `RateLimitError` (`retry_after`), `ResponseFormatError`, `NotFoundError`
  (base of `AccountNotFoundError`), `TokenStorageLockedError`; every library
  exception (including `TokenStorageError`) derives from `ComdirectAPIError`
  and carries `status_code` and structured `BusinessMessage`s.
- Typed dates in brokerage models, `Order.subOrders`, instrument
  `staticData`/`orderDimensions`/`fundsDistribution`/`derivativeData`,
  `.raw` source dicts, `Transaction.valuta_date`.
- `py.typed` marker; `__version__` read from package metadata.

### Fixed

- Token file writes use a unique `mkstemp` temp file (`0600`), `fsync` and
  `os.replace` — no predictable `.tmp` name that could be pre-created as a
  symlink.
- `401` responses trigger exactly one coordinated refresh and one retry.
- Concurrent requests share a single refresh; refresh results are discarded
  if a newer login replaced the tokens meanwhile.
- The reauth callback runs exactly once per rejected refresh token and can
  no longer delete tokens obtained afterwards.
- Concurrent `authenticate()` calls share one login (one TAN).
- The background refresh starts after restoring tokens and after explicit
  refreshes, and survives transient errors with capped backoff.
- Push-TAN polling evaluates non-200 answers, honours `Retry-After`, caps each
  request's timeout at the remaining TAN time and only follows same-origin
  polling links.
- Auth responses are validated (status, `token_type`, non-empty tokens,
  positive `expires_in`); redirects are never followed.
- Document downloads only return `200` responses whose content type matches
  the `Accept` header.
- Brokerage filters use the Swagger names `isin`/`wkn` (were `ISIN`/`WKN`).
- IDs are percent-encoded in URL paths; identifiers are masked in logs.

### Changed

- Packaging uses PEP 621 metadata (Poetry 2.5.3 lock), supports Python
  3.9–3.14 and `httpx` 0.27–0.28.
- CI: SHA-pinned actions, Python 3.9–3.14 matrix, coverage gate (85 %),
  wheel install smoke test; Dependabot for pip/Poetry and GitHub Actions.

## [0.1.0] — 2025-11-12

Initial release on PyPI: OAuth2 + push-TAN login, automatic token refresh,
account balances and transactions, optional token persistence.
