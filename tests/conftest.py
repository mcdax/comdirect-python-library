"""Shared fixtures: an in-memory fake of the comdirect API.

``FakeComdirect`` implements the OAuth/session/TAN flow and the read
endpoints closely enough to drive :class:`ComdirectClient` through realistic
sequences via ``httpx.MockTransport`` — no network, no real credentials. All
identifiers are synthetic.

Token behaviour follows the live test of 2026-12-13 (COMDIRECT_API.md):

* a refresh rotates the refresh token and invalidates *all* older access
  tokens (they get ``401`` without body);
* a used refresh token gets ``400 invalid_grant`` — nothing else is locked,
  the newest refresh token keeps working;
* ``DELETE /oauth/revoke`` with the current access token → ``204`` and the
  refresh token is dead; with an older access token → ``401``.
"""

import asyncio
import json
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from comdirect_client import client as client_module
from comdirect_client.client import ComdirectClient

BASE = "https://api.comdirect.de"
CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-XYZ"
USERNAME = "12345678"
PASSWORD = "secret-password-123"
SESSION_UUID = "0A1B2C3D4E5F60718293A4B5C6D7E8F9"
CHALLENGE_ID = "987654321"
AUTH_ID = "A1A1A1A1A1A1A1A1A1A1A1A1A1A1A1A1"
ACCOUNT_ID = "0F0F0F0F0F0F4F0FAF0F0F0F0F0F0F01"

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


def json_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def transaction(
    ref: str, booking_date: str = "2026-01-15", amount: str = "-10.00"
) -> dict[str, Any]:
    return {
        "reference": ref,
        "bookingStatus": "BOOKED",
        "bookingDate": booking_date,
        "valutaDate": booking_date,
        "newTransaction": False,
        "amount": {"value": amount, "unit": "EUR"},
        "remittanceInfo": "01Synthetic purpose text",
        "transactionType": {"key": "TRANSFER", "text": "Transfer"},
    }


def balance(account_id: str = ACCOUNT_ID, with_account: bool = True) -> dict[str, Any]:
    item: dict[str, Any] = {
        "accountId": account_id,
        "balance": {"value": "1000.50", "unit": "EUR"},
        "balanceEUR": {"value": "1000.50", "unit": "EUR"},
        "availableCashAmount": {"value": "950.00", "unit": "EUR"},
        "availableCashAmountEUR": {"value": "950.00", "unit": "EUR"},
    }
    if with_account:
        item["account"] = {
            "accountId": account_id,
            "accountDisplayId": "9999999999",
            "currency": "EUR",
            "clientId": "C0C0C0C0C0C0C0C0C0C0C0C0C0C0C0C0",
            "accountType": {"key": "CA", "text": "Checking account"},
            "iban": "DE00999999999999999999",
        }
    return item


class FakeComdirect:
    """Stateful fake of the comdirect API (see module docstring)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.counter = 0
        self.expires_in = 599
        # Valid banking-scope access tokens and refresh tokens.
        self.access_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.two_factor_tokens: set[str] = set()
        self.activated: set[str] = set()
        self.tan_statuses: list[str] = ["PENDING", "AUTHENTICATED"]
        # The user's preferred TAN method: step 3 answers with it unless the
        # request header asks for another available one (PDF §2.3). Default:
        # photoTAN preferred, so a login only works if push-TAN is requested.
        self.tan_type = "P_TAN"
        self.available_tan_types: list[str] = ["P_TAN_PUSH", "P_TAN"]
        self.poll_href = f"/api/session/v1/authentications/{AUTH_ID}"
        self.transactions: list[dict[str, Any]] = [transaction(f"REF{i:05d}") for i in range(3)]
        self.ignore_paging_first = False
        self.omit_paging = False
        # Fail loudly instead of looping forever when a test exceeds this.
        self.request_budget: int | None = None
        # Queues of responses/callables that take precedence for a route key.
        self.overrides: dict[str, list[Any]] = {}
        # Optional async hook awaited before answering a refresh.
        self.refresh_gate: asyncio.Event | None = None
        # Real suspension point in the refresh handler (network latency).
        self.refresh_delay = 0.0

    # -- helpers -----------------------------------------------------------

    def next_token(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter:04d}"

    def issue_banking_tokens(self, *, rotate: bool = False) -> dict[str, Any]:
        """New token pair; ``rotate`` (refresh) invalidates all older access tokens."""
        access, refresh = self.next_token("access"), self.next_token("refresh")
        if rotate:
            self.access_tokens.clear()
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return {
            "access_token": access,
            "token_type": "bearer",
            "refresh_token": refresh,
            "expires_in": self.expires_in,
            "scope": "BANKING_RW BROKERAGE_RW MESSAGES_RO REPORTS_RO SESSION_RW",
        }

    def count(self, method: str, path: str, *, grant: str | None = None) -> int:
        n = 0
        for r in self.requests:
            if r.method != method or r.url.path != path:
                continue
            if grant is not None:
                form = urllib.parse.parse_qs(r.content.decode())
                if form.get("grant_type", [None])[0] != grant:
                    continue
            n += 1
        return n

    def push(self, key: str, *responses: Any) -> None:
        """Queue overrides for ``key`` (``"refresh"``, ``"password"``, or
        ``"METHOD /path"``). Items are responses, exceptions or callables."""
        self.overrides.setdefault(key, []).extend(responses)

    async def _take_override(self, key: str, request: httpx.Request) -> httpx.Response | None:
        queue = self.overrides.get(key)
        if not queue:
            return None
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(request)
            if asyncio.iscoroutine(item):
                item = await item
        return item  # type: ignore[no-any-return]

    # -- transport handler ---------------------------------------------------

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.request_budget is not None and len(self.requests) > self.request_budget:
            raise AssertionError("request budget exceeded (endless loop?)")
        path = request.url.path
        key = f"{request.method} {path}"
        if request.url.host != "api.comdirect.de":
            return httpx.Response(599, text="wrong host")
        override = await self._take_override(key, request)
        if override is not None:
            return override
        if path == "/oauth/token":
            return await self._token(request)
        if path == "/oauth/revoke":
            token = self._bearer(request)
            if token not in self.access_tokens:
                return httpx.Response(401)
            self.access_tokens.discard(token)
            self.refresh_tokens.clear()
            return httpx.Response(204)
        if path.startswith("/api/session/"):
            return self._session(request)
        token = self._bearer(request)
        if token not in self.access_tokens:
            return httpx.Response(401)  # live: no body, no Content-Type
        return self._api(request)

    @staticmethod
    def _bearer(request: httpx.Request) -> str:
        return request.headers.get("authorization", "").removeprefix("Bearer ")

    async def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in urllib.parse.parse_qs(request.content.decode()).items()}
        if form.get("client_id") != CLIENT_ID or form.get("client_secret") != CLIENT_SECRET:
            return json_response(401, {"error": "invalid_client"})
        grant = form.get("grant_type")
        if grant == "password":
            override = await self._take_override("password", request)
            if override is not None:
                return override
            if form.get("username") != USERNAME or form.get("password") != PASSWORD:
                return json_response(401, {"error": "invalid_grant"})
            token = self.next_token("twofactor")
            self.two_factor_tokens.add(token)
            return json_response(
                200,
                {
                    "access_token": token,
                    "token_type": "bearer",
                    "refresh_token": self.next_token("tf-refresh"),
                    "expires_in": 599,
                    "scope": "TWO_FACTOR",
                },
            )
        if grant == "cd_secondary":
            override = await self._take_override("secondary", request)
            if override is not None:
                return override
            if form.get("token") not in self.activated:
                return json_response(401, {"error": "invalid_token"})
            return json_response(200, self.issue_banking_tokens())
        if grant == "refresh_token":
            if self.refresh_gate is not None:
                await self.refresh_gate.wait()
            if self.refresh_delay:
                await asyncio.sleep(self.refresh_delay)
            override = await self._take_override("refresh", request)
            if override is not None:
                return override
            old = form.get("refresh_token")
            if old not in self.refresh_tokens:
                return json_response(
                    400, {"error": "invalid_grant", "error_description": "Invalid refresh token"}
                )
            self.refresh_tokens.discard(old)
            return json_response(200, self.issue_banking_tokens(rotate=True))
        return json_response(400, {"error": "unsupported_grant_type"})

    def _session(self, request: httpx.Request) -> httpx.Response:
        token = self._bearer(request)
        if token not in self.two_factor_tokens:
            return json_response(401, {"error": "invalid_token"})
        path = request.url.path
        sessions = "/api/session/clients/user/v1/sessions"
        if request.method == "GET" and path == sessions:
            return json_response(200, [{"identifier": SESSION_UUID, "sessionTanActive": False}])
        if request.method == "POST" and path == f"{sessions}/{SESSION_UUID}/validate":
            # Requesting P_TAN_PUSH works (verified live 2026-12-13). Assumption
            # (not verified): an unavailable requested type falls back to the
            # preferred one instead of an error.
            try:
                requested = json.loads(request.headers["x-once-authentication-info"])["typ"]
            except (KeyError, TypeError, ValueError):
                requested = None
            typ = requested if requested in self.available_tan_types else self.tan_type
            info = {
                "id": CHALLENGE_ID,
                "typ": typ,
                "availableTypes": self.available_tan_types,
                "link": {"href": self.poll_href, "rel": "self", "method": "GET"},
            }
            return json_response(
                201,
                {"identifier": SESSION_UUID},
                headers={"x-once-authentication-info": json.dumps(info)},
            )
        if request.method == "GET" and path == f"/api/session/v1/authentications/{AUTH_ID}":
            status = (
                self.tan_statuses.pop(0) if len(self.tan_statuses) > 1 else self.tan_statuses[0]
            )
            return json_response(200, {"status": status})
        if request.method == "PATCH" and path == f"{sessions}/{SESSION_UUID}":
            info = json.loads(request.headers.get("x-once-authentication-info", "{}"))
            if info != {"id": CHALLENGE_ID}:
                return json_response(422, {"code": "UNPROCESSABLE_ONCE_AUTHENTICATION_INFO_HEADER"})
            self.activated.add(token)
            return json_response(200, {"identifier": SESSION_UUID, "sessionTanActive": True})
        return json_response(404, {})

    def _api(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        if path == "/api/banking/clients/user/v2/accounts/balances":
            with_account = "account" not in params.get("without-attr", "")
            return json_response(
                200,
                {
                    "paging": {"index": 0, "matches": 1},
                    "values": [balance(with_account=with_account)],
                },
            )
        if path == f"/api/banking/v1/accounts/{ACCOUNT_ID}/transactions":
            count = int(params.get("paging-count", "20"))
            first = 0 if self.ignore_paging_first else int(params.get("paging-first", "0"))
            values = self.transactions[first : first + count]
            if self.omit_paging:
                return json_response(200, {"values": values})
            return json_response(
                200,
                {"paging": {"index": first, "matches": len(self.transactions)}, "values": values},
            )
        if path.startswith("/api/banking/v1/accounts/"):
            return httpx.Response(404)
        if path == "/api/brokerage/clients/user/v3/depots":
            return json_response(
                200,
                {
                    "paging": {"index": 0, "matches": 1},
                    "values": [
                        {"depotId": "DEPOT1", "depotDisplayId": "1111111111", "clientId": "C1"}
                    ],
                },
            )
        if path == "/api/brokerage/v3/depots/DEPOT1/positions":
            return json_response(200, {"values": [_position(params)]})
        if path == "/api/brokerage/v3/depots/DEPOT1/positions/POS1":
            return json_response(200, _position(params))
        if path == "/api/brokerage/v3/depots/DEPOT1/transactions":
            return json_response(
                200,
                {
                    "values": [
                        {
                            "transactionId": "DT1",
                            "bookingDate": "2026-02-03",
                            "businessDate": "2026-02-02",
                            "settlementDate": "2026-02-05T10:00:00+01:00",
                            "transactionType": "BUY",
                        }
                    ]
                },
            )
        if path == "/api/brokerage/depots/DEPOT1/v3/orders":
            return json_response(200, {"values": [_order()]})
        if path == "/api/brokerage/v3/orders/ORDER1":
            return json_response(200, _order())
        if path == "/api/brokerage/v1/instruments/DE0000000001":
            return json_response(
                200,
                {
                    "values": [
                        {
                            "instrumentId": "INSTR1",
                            "isin": "DE0000000001",
                            "wkn": "000001",
                            "name": "Synthetic AG",
                            "staticData": {"currency": "EUR", "instrumentType": "SHARE"},
                        }
                    ]
                },
            )
        if path == "/api/brokerage/v1/instruments/UNKNOWN":
            return json_response(200, {"paging": {"index": 0, "matches": 0}, "values": []})
        if path == "/api/messages/clients/user/v2/documents":
            return json_response(
                200,
                {
                    "paging": {"index": 0, "matches": 1},
                    "values": [
                        {
                            "documentId": "DOC1",
                            "name": "Synthetic statement",
                            "mimeType": "application/pdf",
                            "dateCreation": "2026-03-01",
                            "documentMetaData": {"predocumentExists": True},
                        }
                    ],
                },
            )
        if path == "/api/messages/v2/documents/DOC1":
            if "application/pdf" not in request.headers.get("accept", ""):
                return httpx.Response(406)
            return httpx.Response(
                200, content=b"%PDF-1.4 synthetic", headers={"content-type": "application/pdf"}
            )
        if path == "/api/messages/v2/documents/DOC1/predocument":
            return httpx.Response(
                200,
                content=b"<html>pre</html>",
                headers={"content-type": "text/html;charset=UTF-8"},
            )
        if path == "/api/reports/participants/user/v1/allbalances":
            return json_response(
                200,
                {
                    "values": [
                        {
                            "productId": "P1",
                            "productType": "ACCOUNT",
                            "balance": {"balance": {"value": "1.00", "unit": "EUR"}},
                        }
                    ]
                },
            )
        return httpx.Response(404)


def _position(params: httpx.QueryParams) -> dict[str, Any]:
    item: dict[str, Any] = {
        "depotId": "DEPOT1",
        "positionId": "POS1",
        "wkn": "000001",
        "quantity": {"value": "10", "unit": "XXX"},
        "currentPrice": {
            "price": {"value": "12.34", "unit": "EUR"},
            "priceDateTime": "2026-03-02T17:35:00+01:00",
        },
    }
    if params.get("with-attr") == "instrument":
        item["instrument"] = {"instrumentId": "INSTR1", "wkn": "000001", "name": "Synthetic AG"}
    return item


def _order() -> dict[str, Any]:
    return {
        "orderId": "ORDER1",
        "depotId": "DEPOT1",
        "orderType": "ONE_CANCELS_OTHER",
        "creationTimestamp": "2026-03-02T09:00:00,123456Z",
        "validity": "2026-03-31",
        "subOrders": [
            {"orderId": "ORDER1-1", "orderType": "LIMIT", "legNumber": 1},
            {"orderId": "ORDER1-2", "orderType": "STOP_MARKET", "legNumber": 2},
        ],
        "executions": [{"executionId": "EX1", "executionTimestamp": "2026-03-02T09:00:01,5Z"}],
    }


@pytest.fixture
def fake() -> FakeComdirect:
    return FakeComdirect()


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make retry/backoff delays tiny so tests stay fast."""
    monkeypatch.setattr(client_module, "_REFRESH_RETRY_BASE_DELAY", 0.001)
    monkeypatch.setattr(client_module, "_LOOP_BACKOFF_INITIAL", 0.01)
    monkeypatch.setattr(client_module, "_LOOP_BACKOFF_MAX", 0.02)


@pytest.fixture
async def make_client(fake: FakeComdirect) -> AsyncIterator[Callable[..., ComdirectClient]]:
    created: list[tuple[ComdirectClient, httpx.AsyncClient]] = []

    def _make(handler: Handler | None = None, **kwargs: Any) -> ComdirectClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler or fake.handler), timeout=5)
        kwargs.setdefault("tan_poll_interval_seconds", 0.01)
        kwargs.setdefault("tan_timeout_seconds", 2)
        username = kwargs.pop("username", USERNAME)
        client = ComdirectClient(
            CLIENT_ID, CLIENT_SECRET, username, PASSWORD, http_client=http, **kwargs
        )
        created.append((client, http))
        return client

    yield _make
    for client, http in created:
        await client.close()
        await http.aclose()


async def login(client: ComdirectClient) -> None:
    await client.authenticate()
    assert client.is_authenticated()


async def settle_callbacks(client) -> None:
    """Wait until scheduled reauth callbacks have finished."""
    for _ in range(100):
        if not client._reauth_tasks:
            return
        await asyncio.gather(*client._reauth_tasks, return_exceptions=True)
        await asyncio.sleep(0)  # let the done callbacks run
    raise AssertionError("reauth callbacks did not finish")


@pytest.fixture
def log_capture(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("DEBUG")
    return caplog
