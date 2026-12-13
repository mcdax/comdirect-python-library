# Comdirect Python API Client

[![PyPI version](https://img.shields.io/pypi/v/comdirect-client.svg)](https://pypi.org/project/comdirect-client/)
[![Tests](https://github.com/mcdax/comdirect-python-library/actions/workflows/tests.yml/badge.svg)](https://github.com/mcdax/comdirect-python-library/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Async Python client for the comdirect Banking and Brokerage API. Handles
the OAuth2 + push-TAN login flow, refreshes tokens in the background, and
gives you typed dataclasses for the main read-only endpoints: account
balances and transactions, depots, positions, depot transactions, orders,
instrument lookup, PostBox documents and the `allbalances` report. Not
wrapped (yet): the single-account balance endpoint, order dimensions
(`/brokerage/v3/orders/dimensions`), quotes and every write operation
(orders, transfers, order validation/cost indication).

> **Heads up**: This code is AI-assisted but has been reviewed and run
> against production. Every read-only method was end-to-end verified
> against a real account on 2026-04-16 — see
> [`COMDIRECT_API.md`](COMDIRECT_API.md) for the details, including a
> corrected `remittanceInfo` parser, live pagination limits, and
> verified Accept-header behaviour for document downloads. The hardening
> in 0.2.0 (token handling, error mapping, retries) is covered by an offline
> test suite against a simulated API; it has not been re-run against
> production yet.

> **Version note**: PyPI currently has only **0.1.0**, which contains the
> banking basics (balances, transactions) but none of the brokerage,
> messages, reports, pagination or hardening features described here. They
> ship with **0.2.0** (unreleased, see [`CHANGELOG.md`](CHANGELOG.md)).
> Until then install from Git (see below).

## Features

- **Full OAuth2 + TAN auth** — 5-step flow, push-TAN polling, session activation; concurrent `authenticate()` calls share one login (one TAN).
- **Automatic token refresh** — background task refreshes 120s before expiry; single-flight refresh, one coordinated refresh + retry on `401`; a refresh that may have reached the server is never resent automatically (single-use refresh tokens), unsent ones back off with a shared retry block.
- **Token persistence** — optional versioned token file bound to client id, user and API origin; atomic `0600` writes, locked against concurrent use.
- **Explicit logout** — `logout()` revokes the tokens server-side and tells you whether the server confirmed it.
- **Banking endpoints** — balances + transactions (incl. `>500` pagination helper).
- **Brokerage endpoints** — depots, positions, depot transactions, orders, instrument lookup.
- **Messages endpoints** — PostBox document list + binary download (PDF/HTML).
- **Reports endpoint** — `allbalances` cross-product view (accounts, depots, cards, loans).
- **Verified `remittanceInfo` parser** — 37/35-char windows, SEPA label extraction, whitespace normalization.
- **Typed dataclasses** — `Account`, `AccountBalance`, `Transaction`, `Depot`, `DepotPosition`, `Order`, `Document`, `ProductBalance`, etc.
- **Typed errors** — library failures are raised as subclasses of `ComdirectAPIError` (rate limits with `retry_after`, transport problems, unknown refresh outcomes, unexpected responses, structured `BusinessMessage`s). Programming errors such as invalid arguments raise `ValueError`.
- **Privacy-aware** — model `repr()`s mask identifiers and hide names/IBAN/remittance text; exception texts carry no response values.
- **Configurable TAN timing** — if your phone approval takes longer than 60s.

## Official references

- [comdirect REST API PDF](https://kunde.comdirect.de/cms/media/comdirect_REST_API_Dokumentation.pdf) (German, April 2020)
- [comdirect REST API Swagger](https://kunde.comdirect.de/cms/media/comdirect_rest_api_swagger.json)
- [`COMDIRECT_API.md`](COMDIRECT_API.md) — our verified notes, including pitfalls not in the official docs (remittance parsing, pagination rules, 406 on documents, etc.)

---

## Installation

```bash
# 0.2.0 is not on PyPI yet — install from Git:
pip install "comdirect-client @ git+https://github.com/mcdax/comdirect-python-library.git"

# Once 0.2.0 is released:
pip install "comdirect-client>=0.2"
```

Requires Python 3.11+. Sole runtime dependency is `httpx` (0.27 or 0.28). The
package ships type information (`py.typed`).

For development:

```bash
git clone https://github.com/mcdax/comdirect-python-library.git
cd comdirect-python-library
poetry install --with dev
```

---

## Quick start

```python
import asyncio
import os
from comdirect_client import ComdirectClient


async def main():
    async with ComdirectClient(
        client_id=os.environ["COMDIRECT_CLIENT_ID"],
        client_secret=os.environ["COMDIRECT_CLIENT_SECRET"],
        username=os.environ["COMDIRECT_USERNAME"],
        password=os.environ["COMDIRECT_PASSWORD"],
        token_storage_path=os.path.expanduser("~/.comdirect_tokens.json"),
    ) as client:
        # First run: triggers push-TAN on your phone (approve within 60s).
        # Later runs: reuses tokens from disk, no TAN needed.
        if not client.is_authenticated():
            await client.authenticate()

        balances = await client.get_account_balances()
        for b in balances:
            kind = b.account.accountType.key if b.account else "?"
            print(f"…{b.accountId[-4:]} ({kind}): {b.balance.value} {b.balance.unit}")

        if balances:
            txs = await client.get_transactions(balances[0].accountId, paging_count=20)
            for tx in txs[:5]:
                date = tx.bookingDate or tx.valutaDate
                amt = f"{tx.amount.value} {tx.amount.unit}" if tx.amount else "n/a"
                kind = tx.transactionType.key if tx.transactionType else ""
                print(f"  {date} {amt:>15}  {kind:>20}  {' / '.join(tx.remittance_lines[:1])}")


asyncio.run(main())
```

---

## API reference

### Client construction

<!-- signature:ComdirectClient -->
```text
ComdirectClient(
    client_id: str,
    client_secret: str,
    username: str,
    password: str,
    base_url: str = "https://api.comdirect.de",
    reauth_callback: Callable[[str], None | Awaitable[None]] | None = None,
    token_refresh_threshold_seconds: int = 120,
    timeout_seconds: float = 30.0,
    token_storage_path: str | None = None,
    *,
    tan_status_callback: Callable[[str, dict], None | Awaitable[None]] | None = None,
    tan_timeout_seconds: float = 60,
    tan_poll_interval_seconds: float = 1.0,
    allow_insecure_http: bool = False,
    http_client: httpx.AsyncClient | None = None,
)
```

The positional parameters are exactly those of 0.1.0; everything added later
is keyword-only.

- Use as an async context manager (`async with ComdirectClient(...) as client:`), or call `await client.close()` on shutdown.
- `base_url` must be `https`. Plain `http` is only accepted with `allow_insecure_http=True` (local test servers). Polling links returned by the server are only followed if they are relative or point to the same origin.
- `token_storage_path` enables persistent login across process restarts — see [Token management](#token-management).
- `reauth_callback(reason)` runs (sync or async) when the stored refresh token was rejected and the tokens were dropped (`"token_refresh_failed"` / `"automatic_refresh_failed"`), or when a refresh had an unknown outcome and the tokens are kept but not resent automatically (`"refresh_outcome_unknown"`, also for such a state loaded from the token file).
- `tan_status_callback(status, data)` fires during push-TAN polling — status is one of `"requested"`, `"pending"`, `"approved"`, `"timeout"`. It may be sync or return an awaitable (e.g. an `async def`), which is awaited inline — keep it short, the login waits for it. Errors in it are logged and swallowed.
- Timing parameters are validated: `token_refresh_threshold_seconds` 1–3600 (capped at half the token lifetime at runtime), `timeout_seconds` > 0, `tan_poll_interval_seconds` < `tan_timeout_seconds`. The TAN timeout is a hard deadline for the polling phase: a poll still running when it expires is cancelled, and an approval that arrives later is not accepted (`TANTimeoutError`) — also when a blocked event loop delays the deadline check. Steps 4b/5 after the approval use the normal `timeout_seconds`.
- `http_client` lets you pass a pre-configured `httpx.AsyncClient` (proxies, custom transport); the client does not close it. Redirects are never followed.

### Authentication

| Method | What it does |
|---|---|
| `await authenticate()` | Runs the full 5-step flow and triggers a push-TAN. Concurrent calls share one login. A failed login leaves existing tokens untouched and is never retried automatically (five unanswered TAN challenges lock the online banking access). `logout()` and `close()` cancel a running login: waiting callers then get `AuthenticationError` (logout) or `ClientClosedError` (close) — `CancelledError` only if the caller itself was cancelled; a login requested during `logout()` starts after it. Called from a reauth callback that was scheduled before a `logout()`, it raises `AuthenticationError` without contacting the server (a stale callback cannot undo a logout). Raises `AuthenticationError`, `TANTimeoutError`, `SessionActivationError`, plus `TransportError` / `RateLimitError` / `ServerError` for transport/server problems. Only push-TAN (`P_TAN_PUSH`) is supported headlessly: it is requested explicitly (not yet verified against the live API); if comdirect still answers with another method, `AuthenticationError` asks you to set push-TAN as the preferred TAN method in the comdirect app (no polling). |
| `await refresh_token()` | Refreshes the token pair now. Returns `False` if there is no refresh token, if it was rejected (tokens dropped, reauth callback runs), during a retry block, or on any other failure (tokens kept). After an unknown outcome it *does* resend the current refresh token (opt-in; a rotated token is then rejected). Raises `TokenStorageError` if the token file cannot be marked before sending (write-ahead, see below; nothing is sent). Normally the background task does this for you. |
| `await logout()` | Cancels a running login, the background task and running reauth callbacks, waits for a refresh already on the wire (at most `timeout_seconds` + 1 s; an aborted refresh counts as unknown outcome and is never resent), refreshes an expired access token unless the last refresh had an unknown outcome, revokes the tokens (`DELETE /oauth/revoke`) with a valid access token and deletes them locally, including the token file. Returns `True` only if the server confirmed with `200`/`204`; `False` (no valid access token, revoke failed or not confirmed) means the refresh token may still be valid server-side until it expires. Local state is cleared in every case (also on errors/cancellation); a token file that cannot be deleted raises `TokenStorageError`. A `close()` started meanwhile waits for the logout (refresh and revoke included). The next use needs a new TAN. |
| `await close()` | Lets a `logout()` that already began finish, stops background work, waits (at most `timeout_seconds` + 1 s) for a refresh already on the wire so a rotated token is saved (otherwise the refresh is aborted and stays an unknown outcome), closes the HTTP client and releases the token-file lock. Concurrent calls wait for the same cleanup; cancelling a caller does not abort it (the file stays locked until it is done). Tokens are kept (memory and file) for the next start. Afterwards network operations (API calls, `authenticate()`, `refresh_token()`, `logout()`) raise `ClientClosedError`; `close()` stays a no-op. |
| `is_authenticated()` | True if tokens are loaded (even if expired — the refresh token may still be valid). |
| `get_token_expiry()` | The current access token's expiry as a UTC-aware `datetime`. |
| `register_reauth_callback(cb)` / `register_tan_status_callback(cb)` | Replace the callbacks after construction. |

### Banking

```python
balances = await client.get_account_balances()

account_id = balances[0].accountId

txs = await client.get_transactions(
    account_id,
    transaction_state="BOOKED",           # BOOKED / NOTBOOKED / BOTH
    transaction_direction="DEBIT",        # CREDIT / DEBIT / CREDIT_AND_DEBIT
    paging_first=0,                       # > 0 requires transaction_state="BOOKED"
    # keyword-only (new in 0.2.0):
    min_booking_date="2025-06-01",        # ISO date or datetime.date; unlocks history > 6 months
    max_booking_date="2025-12-31",
    paging_count=500,                     # 1-500, default 500; None = server default (20)
)

all_booked = await client.fetch_all_booked_transactions(
    account_id,
    min_booking_date="2020-01-01",
)
# Pages with transactionState=BOOKED until paging.matches is reached,
# advancing by the rows actually received, de-duplicating by reference and
# stopping if the server stops making progress. This is the only way to get
# more than 500 transactions per account.
```

With `with_attributes=False`, `get_account_balances()` omits the account
master data and `AccountBalance.account` is `None`.

Full discussion of pagination rules (why `paging-first` requires `BOOKED`, why the default response is capped, how `matches` works) is in [`COMDIRECT_API.md`](COMDIRECT_API.md).

### Brokerage

```python
depots = await client.get_depots()
depot = depots[0]

positions = await client.get_depot_positions(depot.depotId)
if positions:
    position = await client.get_depot_position(depot.depotId, positions[0].positionId)

dtxs = await client.get_depot_transactions(depot.depotId, isin="US0378331005",
                                           min_booking_date="-30d")
orders = await client.get_depot_orders(depot.depotId,
                                       min_creation_timestamp="2026-01-01T00:00:00,00")
if orders:
    order = await client.get_order(orders[0].orderId)   # incl. executions and subOrders

# WKN/ISIN/mnemonic/UUID; raises NotFoundError if nothing matches.
instrument = await client.get_instrument("US0378331005", with_attributes="staticData")
```

Filter names follow the Swagger (`isin`, `wkn`, ...). For depot transactions,
`booking_status`, `transaction_direction`, `transaction_type`,
`max_booking_date` and the transaction-value filters are only documented in
the PDF and not verified live.

Date/timestamp format conventions differ across brokerage endpoints — see the table in [`COMDIRECT_API.md`](COMDIRECT_API.md#brokerage-date--timestamp-filter-conventions).

Order write operations (place / modify / cancel / prevalidation / cost indication / quote flow) are deliberately **not** wrapped — they require per-transaction TAN re-approval. Open an issue or a PR if you need them.

### Messages / documents

```python
docs = await client.get_documents(paging_count=50)

# Download one document (PDF or HTML) as bytes.
content, mime_type = await client.get_document_content(docs[0].documentId)

# For documents with a predocument (Vorschaltseite):
if docs[0].documentMetaData and docs[0].documentMetaData.predocumentExists:
    pre_content, pre_mime = await client.get_document_content(
        docs[0].documentId, predocument=True
    )
```

`min_document_date` / `max_document_date` are **experimental**: they are in
neither the Swagger nor the PDF and were not verified against production.

Only a `200` response whose `Content-Type` matches the `Accept` header is
returned as a document; JSON bodies (`application/json`, `*+json`) always
raise `ResponseFormatError`, even with `accept="*/*"`.
The library sends `Accept: application/pdf, text/html` for document downloads. Sending `Accept: application/json` triggers `406 Not Acceptable` from the server — that's an API design choice, not a library bug (verified against production on 2026-04-16).

### Reports

```python
all_balances = await client.get_all_balances()
# Returns ProductBalance entries across accounts, depots, cards, loans,
# and fixed-term savings. Each entry's .balance is kept as a raw dict
# because the shape depends on .productType — branch on productType and
# index into balance yourself.

for p in all_balances:
    # repr(p) masks productId and hides the raw balance dict; print only
    # what you need.
    print(p.productType, f"…{p.productId[-4:]}")
```

---

## Data models

All response bodies are parsed into dataclasses with `from_dict` classmethods. Monetary amounts use `Decimal`.
Dates: fields the Swagger types as `DateString` are `datetime.date`
(`Transaction.bookingDate`, `DepotTransaction.bookingDate`/`businessDate`,
`Order.validity`); timestamps are `datetime` normalized to UTC
(`tzinfo=timezone.utc`, offsets in the response are converted)
(`Price.priceDateTime`, `DepotTransaction.settlementDate`,
`Order.creationTimestamp`, `Execution.executionTimestamp`); unparseable values
become `None`. `Transaction.valutaDate` stays the raw string as in 0.1.0
because the Swagger warns it can be invalid (`2019-12-32`) — use
`Transaction.valuta_date` for a parsed `date`. `Document.dateCreation` and
`DocumentMetadata.dateRead` stay strings (format not specified).
Brokerage models keep the full source dict in `.raw`, so attributes requested
via `with-attr` are never lost. Items that do not match the expected shape
(missing fields, invalid amounts) raise `ResponseFormatError`.

`repr()` of the models masks identifiers (account/client/depot/order/document
ids, IBANs, references, mandate ids) to their last four characters and hides
names, remittance text (also `ParsedRemittance`), document names and raw
report balances, so logging a model does not leak personal data. The
attributes keep the full values.

### Banking

- `Account` — master data (`accountId`, `accountDisplayId`, `currency`, `clientId`, `accountType: EnumText`, optional `iban`, `bic`, `creditLimit`)
- `AccountBalance` — `accountId`, `account: Account | None`, `balance: AmountValue`, `balanceEUR`, `availableCashAmount`, `availableCashAmountEUR`
- `Transaction` — `bookingStatus`, `reference`, `valutaDate`, `newTransaction`, optional `amount`, `transactionType`, `remittanceInfo`, `bookingDate`, `remitter`, `debtor`, `creditor`, `endToEndReference`, `directDebitCreditorId`, `directDebitMandateId`
  - `.remittance_lines` — Buchungstext as rendered by the banking web UI (one entry per on-screen line)
  - `.remittance` — full `ParsedRemittance` with `buchungstext_lines`, `end_to_end_reference`, `mandate_reference`, `creditor_id` extracted from the SEPA labels embedded in `remittanceInfo`

### Brokerage

- `Depot`, `DepotPosition`, `DepotTransaction`, `Order` (with `subOrders`), `Execution`, `Instrument` (with optional `staticData`, `orderDimensions`, `fundsDistribution`, `derivativeData`), `Price`

### Messages

- `Document`, `DocumentMetadata`

### Reports

- `ProductBalance` (with raw `balance` dict — shape varies by `productType`)

### Shared

- `AmountValue { value: Decimal, unit: str }`
- `EnumText { key: str, text: str }` — match on `key`, the `text` is a German-ish display string
- `AccountInformation { holderName, iban?, bic? }`

### Remittance parser (important)

The `remittanceInfo` field is a flat string with fixed-width windows — **not** newline-separated as the April-2020 PDF claims. The library's parser is verified against live data and the banking web UI. You generally shouldn't need to parse it yourself, but if you want to:

```python
from comdirect_client import parse_remittance_info

result = parse_remittance_info(tx.remittanceInfo, tx.bookingStatus)
result.buchungstext_lines       # list[str], each one chunk as shown in the web UI
result.end_to_end_reference     # from the 'End-to-End-Ref.:' SEPA label
result.mandate_reference        # from 'CORE / Mandatsref.:'
result.creditor_id              # from 'Gläubiger-ID:'
```

Full rules (37 vs 35 char windows, whitespace collapse, SEPA label extraction, verified test cases) are in [`COMDIRECT_API.md`](COMDIRECT_API.md#remittanceinfo-parsing-verwendungszweck).

---

## Token management

### Background refresh

After `authenticate()`, after a successful refresh, and — for tokens restored
from disk — when entering `async with` or making the first API call, a
background task refreshes the access token ~120 seconds before expiry. You
don't need to call `refresh_token()` yourself.

Refresh behaviour:

- **Single-flight**: concurrent requests that need a refresh share one refresh call. A refresh started for tokens that a login has replaced meanwhile never sends anything.
- **401**: the request is repeated once after one coordinated refresh. A second `401` raises `TokenExpiredError` but keeps the tokens (a `401` can also mean a missing scope for that endpoint).
- **Rejected refresh token** (`invalid_grant` or `invalid_token` with `400`/`401`; `401` without error code): tokens are dropped from memory and file, the reauth callback runs once, requests raise `TokenExpiredError`.
- **Write-ahead**: with a token file, every refresh first saves "outcome unknown" (`fsync`) and only then sends the refresh token; afterwards the file gets the new tokens, is deleted (rejected) or the mark is withdrawn (not sent). A crash or kill during a refresh is therefore an unknown outcome after the restart. If the mark cannot be written, nothing is sent (`TokenStorageError`, retry block).
- **Unknown outcome** (read timeout, connection lost after sending, `5xx` incl. `503`, `408`, malformed or undecodable `200`, a refresh aborted on the wire by `close()`/`logout()`, a crash mid-refresh): the server may already have rotated the single-use refresh token, so it is **not resent automatically** — also not after a restart, because this state is saved in the token file. Tokens are kept and the access token is used while it is valid; then requests raise `RefreshOutcomeUnknownError`. The reauth callback runs once with `"refresh_outcome_unknown"`. Call `refresh_token()` to resend explicitly or `authenticate()` for a new login.
- **Not sent / refused** (connection errors, `429`, `invalid_client` and other refused requests): tokens are kept. Connection errors and `429` are retried twice within the call (honouring `Retry-After` up to 30 s). After that a shared retry block applies to every caller, including the background loop (`Retry-After` or exponential backoff 5 s → 60 s); requests that need a refresh meanwhile raise immediately (`RateLimitError` with the remaining `retry_after`, `TransportError`, ...). The block (at most 24 h; a longer stored block is capped once and written back) is saved in the token file and still applies after a restart (then as `RateLimitError`).
- The background task runs until `close()`/`logout()`. It waits for a new login after a rejected token or an unknown outcome and picks up new tokens (also from a login inside the reauth callback) and new expiry times immediately.

### Persistence

```python
async with ComdirectClient(
    ...,
    token_storage_path="/secure/dir/comdirect_tokens.json",
) as client:
    # First run: TAN. Later runs: the stored refresh token is reused.
    if not client.is_authenticated():
        await client.authenticate()
```

The token file (format version 2):

- also stores the refresh state: `refresh_outcome_unknown` (the last refresh may have been processed — not resent automatically, the reauth callback gets `"refresh_outcome_unknown"` on the first `async with`/call after the restart) and `refresh_not_before` (UTC end of the retry block). Both fields are optional; any `refresh_outcome_unknown` other than missing or `false` (also `null`) counts as `true`. `refresh_outcome_unknown` is set *before* each refresh is sent (write-ahead). A `token_expiry` outside 1970–9000 makes the file unusable (warning, new login); a `token_lifetime` outside 1–86400 s is ignored.

- is **bound** to `client_id`, username and the API origin (stored as a SHA-256 digest). Files written for other credentials, other origins, or in the old unversioned 0.1.x format are ignored with an info log and the client asks for a new login, which then overwrites the file. **Upgrading from 0.1.x therefore needs one new TAN.**
- is written **atomically and durably**: unique temp file in the same directory (`mkstemp`, mode `0600`), `fsync`, `os.replace`, then `fsync` of the directory. An I/O error of that directory `fsync` (e.g. `EIO`, `ENOSPC`) fails the save with `TokenStorageError` — for a refresh this means nothing is sent; filesystems that cannot `fsync` directories (`EINVAL`, `ENOTSUP`, Windows) are accepted. A symlink at the target is replaced, never followed.
- is **only read if safe** (POSIX): regular file, owned by the current user, no group/other permissions, not a symlink. Otherwise the file is ignored with a warning — not silently `chmod`-ed, because such a file may already have leaked; the following login rotates the tokens and rewrites the file with `0600`.
- is **locked**: the client holds an exclusive `flock` on `<file>.lock` from construction until `close()`. A second client or process using the same file gets `TokenStorageLockedError`. Sharing one token file would make both refresh with the same single-use refresh token and log each other out — use one file per process. On Windows (no `fcntl`) no lock is taken; do not share token files there.
- is deleted by `logout()` and when the refresh token is rejected.
- lives in a **trusted, private directory**: the path is made absolute once (the directory is resolved, a symlink at the file itself is not followed), so a later `chdir` does not matter. Use a directory only your user can write (e.g. `0700`) — whoever can write it can replace or delete the file between our checks. A FIFO or other special file at the token or lock path is rejected without blocking.

Tokens are stored in plain text — encrypt the volume if your threat model needs it.

### Reauth callback

```python
async def on_reauth(reason: str) -> None:
    # reason is one of:
    #   "token_refresh_failed"        — refresh during a request/refresh_token() was rejected
    #   "automatic_refresh_failed"    — the background refresh was rejected
    #   "refresh_outcome_unknown"     — a refresh may or may not have been processed;
    #                                   tokens are kept but not resent automatically
    await notify_admin(f"comdirect reauth required: {reason}")

async with ComdirectClient(..., reauth_callback=on_reauth) as client:
    ...
```

The callback may be sync or return any awaitable. It runs once per rejected
refresh token (after the tokens were dropped) or unknown refresh outcome
(also one loaded from the token file), in its own task and without any lock
held: the failing request does not wait for it, and it may call
`authenticate()` — tokens obtained that way are kept and the background
refresh continues with them. It does not run for failures that were not sent,
during `logout()` or after `close()`. `logout()` and `close()` cancel running
callbacks; a callback scheduled before a `logout()` that still calls
`authenticate()` gets `AuthenticationError` (a callback may call `logout()`
and then `authenticate()` itself). A callback may also `await client.close()`
(it is not cancelled by that close). If a running `close()`/`logout()` is
waiting for the callback — e.g. a `finally: await client.close()` or
`logout()` — the call returns at once instead of waiting for itself
(`logout()` returns `False`; during `close()` it raises `ClientClosedError`).
This applies to calls awaited directly in the callback, not in tasks it
spawns. A pending `"refresh_outcome_unknown"` loaded from the token file is
dropped when the tokens change before the callback started (refresh, login,
logout).

---

## Error handling

Library failures are raised as subclasses of `ComdirectAPIError` (including `TokenStorageError`). Invalid arguments raise `ValueError`; cancellation (`asyncio.CancelledError`) and bugs in your own callbacks are not wrapped (callback errors are logged and swallowed). API errors carry `status_code` and `messages` (a list of `BusinessMessage`).

| Exception | Raised when |
|---|---|
| `AuthenticationError` | Bad credentials, unsupported TAN type, malformed or unexpected auth responses (including redirects) |
| `TANTimeoutError` | Push-TAN not approved within `tan_timeout_seconds` |
| `SessionActivationError` | PATCH session activation failed |
| `TokenExpiredError` | Not authenticated, refresh token rejected, `401` even after a refresh, or a refresh needed while `logout()` runs |
| `RefreshOutcomeUnknownError` | A refresh may have been processed (timeout after sending, `5xx`, `408`, malformed/undecodable `200`, aborted on the wire, crash mid-refresh); not resent automatically (also after a restart), original error in `__cause__` if there was one |
| `ClientClosedError` | Network operations (API calls, `authenticate()`, `refresh_token()`, `logout()`) after `close()` began |
| `TransportError` | Connection/protocol failure and every other `httpx` error (`request_sent` tells whether the server may have seen the request) |
| `NetworkTimeoutError` | Timeout (subclass of `TransportError`) |
| `RateLimitError` | `429`; `retry_after` holds the `Retry-After` delay in seconds (or `None`) |
| `ResponseFormatError` | Unexpected status (`3xx`, unexpected `2xx`), content type or body shape, undecodable body (e.g. broken gzip), malformed items, or `fetch_all_booked_transactions` losing track of the pages |
| `NotFoundError` | `404`, or an instrument lookup without result |
| `AccountNotFoundError` | `404` on account endpoints (subclass of `NotFoundError`) |
| `ValidationError` | `422` and other `4xx` on API calls (bad parameter values, unsupported paging, `406`, ...) |
| `ServerError` | `5xx` |
| `TokenStorageError` | Token file unreadable, corrupt or unwritable; `TokenStorageLockedError` if in use |

During login, `4xx` answers raise `AuthenticationError` (`SessionActivationError`
for step 4b). For the token refresh, `invalid_grant` or `invalid_token` (with
`400` or `401`) and `401` without code raise `TokenExpiredError`; other refused refresh
requests such as `invalid_client` raise `AuthenticationError` and keep the
tokens. Exception texts never contain response values: server-supplied OAuth
codes, TAN types and content types are only shown if they are known constants.

comdirect returns structured `BusinessMessage`s in the `x-http-response-info`
header and/or the error body. They are parsed into `exc.messages`
(`severity`, `key`, `message`, `origin`, `args`); branch on `key`
(`exc.message_keys`). The exception text contains only the keys; `args` can
echo request values and are left out of `str()`/`repr()`.

```python
from comdirect_client import ValidationError

try:
    await client.get_transactions(account_id, paging_count=500)
except ValidationError as e:
    if "paging.invalid" in e.message_keys:
        ...
```

### Logging and privacy

The library logs no passwords, secrets or tokens and masks identifiers
(account ids, TAN challenge ids) to their last four characters. **httpx itself
logs every request URL — including account ids — at `INFO`.** Silence it in
production:

```python
import logging

logging.getLogger("httpx").setLevel(logging.WARNING)
```

---

## Persistent client pattern

Keep one `ComdirectClient` alive for the lifetime of your application. Destroying and recreating it each operation cancels the background refresh task and forces a new TAN every ~10 minutes.

### FastAPI example

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from comdirect_client import ComdirectClient


@asynccontextmanager
async def lifespan(app: FastAPI):
    # async with closes the client (background task, HTTP client, token-file
    # lock) on shutdown and also when the login below fails.
    async with ComdirectClient(
        client_id=settings.COMDIRECT_CLIENT_ID,
        client_secret=settings.COMDIRECT_CLIENT_SECRET,
        username=settings.COMDIRECT_USERNAME,
        password=settings.COMDIRECT_PASSWORD,
        token_storage_path="/app/data/comdirect_tokens.json",
    ) as client:
        if not client.is_authenticated():
            await client.authenticate()
        app.state.comdirect = client
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/balances")
async def balances(request: Request):
    client: ComdirectClient = request.app.state.comdirect
    return [
        {"account": f"…{b.accountId[-4:]}", "balance": str(b.balance.value)}
        for b in await client.get_account_balances()
    ]
```

### Long-running daemon

```python
async def main():
    async with ComdirectClient(
        ...,
        token_storage_path="tokens.json",
        reauth_callback=lambda reason: print(f"reauth needed: {reason}"),
    ) as client:
        if not client.is_authenticated():
            await client.authenticate()
        while True:
            balances = await client.get_account_balances()
            print(f"balance: {balances[0].balance.value} {balances[0].balance.unit}")
            await asyncio.sleep(3600)

asyncio.run(main())
```

---

## Running tests

```bash
poetry install
poetry run pytest --cov            # fails below 85 % coverage
poetry run mypy comdirect_client
poetry run black --check comdirect_client tests examples
poetry run ruff check comdirect_client tests examples
```

The suite runs fully offline: `tests/conftest.py` contains a stateful fake of
the comdirect API (OAuth, session/TAN, read endpoints) that drives the real
client through `httpx.MockTransport` — complete logins, `401`/`429`/`5xx`,
token rotation, concurrent requests, restarts with a token file, multi-page
transaction lists. All fixture data is synthetic. README code blocks and the
example script are checked by `tests/test_docs.py`. CI runs on Python
3.11–3.14 and also installs the built wheel in a clean environment.

There is no live test against the real API in this repository; such runs
need real credentials and trigger push-TANs, so they are done manually.

---

## Project structure

```
comdirect_client/
├── __init__.py             — public exports
├── client.py               — ComdirectClient (facade + state + background refresh)
├── http_api.py             — HTTP layer: sending, status/shape validation, OAuth + session calls
├── auth_flow.py            — the 5-step auth as a plain async function
├── remittance.py           — verified 37/35-char remittanceInfo parser
├── models.py               — banking data classes + common types
├── models_brokerage.py     — Depot, DepotPosition, DepotTransaction, Order, ...
├── models_messages.py      — Document, DocumentMetadata
├── models_reports.py       — ProductBalance
├── token_storage.py        — versioned, bound, locked token file
├── exceptions.py           — typed errors + BusinessMessage
├── _redact.py              — masking helpers for logs
└── py.typed                — PEP 561 marker

tests/                      — offline test suite against a simulated API
examples/basic_usage.py     — end-to-end demo with real auth (data-minimal output)
CHANGELOG.md                — release notes
COMDIRECT_API.md            — verified API notes, pitfalls, remittance spec
```

Files are organised by concern — `client.py` is the only stateful piece; everything else is either pure functions or pure data classes.

---

## Disclaimer and license

MIT-licensed. This is an unofficial client — not affiliated with Comdirect Bank AG. Use at your own risk, especially for order placement operations should you extend the library to cover those.
