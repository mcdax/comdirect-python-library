"""Read endpoints, error mapping, pagination and logout against the fake API."""

import asyncio
import urllib.parse
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from conftest import ACCOUNT_ID, FakeComdirect, balance, json_response, login, transaction

from comdirect_client import (
    AccountNotFoundError,
    BusinessMessage,
    ClientClosedError,
    ComdirectAPIError,
    NetworkTimeoutError,
    NotFoundError,
    RateLimitError,
    ResponseFormatError,
    ServerError,
    TokenExpiredError,
    TransportError,
    ValidationError,
)

BALANCES_PATH = "/api/banking/clients/user/v2/accounts/balances"
BALANCES = f"GET {BALANCES_PATH}"
TX_PATH = f"/api/banking/v1/accounts/{ACCOUNT_ID}/transactions"


def last(fake: FakeComdirect, path: str) -> httpx.Request:
    return [r for r in fake.requests if r.url.path == path][-1]


@pytest.fixture
async def client(fake: FakeComdirect, make_client):
    c = make_client()
    await login(c)
    await c._stop_refresh_task()
    return c


# ---------------------------------------------------------------------------
# Banking
# ---------------------------------------------------------------------------


async def test_balances(client, fake) -> None:
    balances = await client.get_account_balances()
    assert balances[0].balance.value == Decimal("1000.50")
    assert balances[0].account is not None
    assert "without-attr" not in last(fake, BALANCES_PATH).url.params


async def test_balances_without_account_attribute(client, fake) -> None:
    balances = await client.get_account_balances(with_attributes=False)
    assert len(balances) == 1
    assert balances[0].account is None
    assert balances[0].accountId == ACCOUNT_ID
    assert last(fake, BALANCES_PATH).url.params["without-attr"] == "account"


async def test_balances_combined_without_attributes(client, fake) -> None:
    await client.get_account_balances(False, "balance")
    assert last(fake, BALANCES_PATH).url.params["without-attr"] == "account,balance"


async def test_transactions_positional_parameters_match_0_1_0(client, fake) -> None:
    # 0.1.0 order: account_id, transaction_state, transaction_direction,
    # paging_first, with_attributes, without_attributes
    await client.get_transactions(ACCOUNT_ID, "BOOKED", "DEBIT", 0, False, "booking")
    params = last(fake, TX_PATH).url.params
    assert params["transactionState"] == "BOOKED"
    assert params["transactionDirection"] == "DEBIT"
    assert params["paging-first"] == "0"
    assert params["without-attr"] == "account,booking"
    assert params["paging-count"] == "500"


async def test_transactions_new_parameters_are_keyword_only(client) -> None:
    with pytest.raises(TypeError):
        await client.get_transactions(ACCOUNT_ID, None, None, None, True, None, "2025-01-01")


async def test_transactions_date_range_and_page_size(client, fake) -> None:
    await client.get_transactions(
        ACCOUNT_ID,
        min_booking_date=date(2025, 6, 1),
        max_booking_date="2025-12-31",
        paging_count=None,
    )
    params = last(fake, TX_PATH).url.params
    assert params["min-bookingDate"] == "2025-06-01"
    assert params["max-bookingDate"] == "2025-12-31"
    assert "paging-count" not in params


@pytest.mark.parametrize("bad", [0, 501, -1, True, 1.5e9])
async def test_transactions_paging_count_validated(client, bad) -> None:
    with pytest.raises(ValueError):
        await client.get_transactions(ACCOUNT_ID, paging_count=bad)


async def test_transactions_parse(client, fake) -> None:
    txs = await client.get_transactions(ACCOUNT_ID)
    assert [t.reference for t in txs] == ["REF00000", "REF00001", "REF00002"]
    assert txs[0].bookingDate == date(2026, 1, 15)
    assert txs[0].valuta_date == date(2026, 1, 15)
    assert txs[0].remittance_lines == ["Synthetic purpose text"]


async def test_unknown_account_raises_account_not_found(client) -> None:
    with pytest.raises(AccountNotFoundError):
        await client.get_transactions("UNKNOWN")


async def test_ids_are_path_encoded(client, fake) -> None:
    with pytest.raises(AccountNotFoundError):
        await client.get_transactions("../../oauth/revoke")
    request = fake.requests[-1]
    assert request.url.raw_path.startswith(b"/api/banking/v1/accounts/..%2F..%2Foauth%2Frevoke")


# ---------------------------------------------------------------------------
# Pagination helper
# ---------------------------------------------------------------------------


async def test_fetch_all_walks_pages_until_matches(client, fake) -> None:
    fake.transactions = [transaction(f"R{i:05d}") for i in range(1200)]
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID, min_booking_date="2020-01-01")
    assert len(txs) == 1200
    calls = [r for r in fake.requests if r.url.path == TX_PATH]
    assert [r.url.params["paging-first"] for r in calls] == ["0", "500", "1000"]
    assert all(r.url.params["transactionState"] == "BOOKED" for r in calls)
    assert all(r.url.params["min-bookingDate"] == "2020-01-01" for r in calls)


async def test_fetch_all_exact_multiple_needs_no_extra_request(client, fake) -> None:
    fake.transactions = [transaction(f"R{i:05d}") for i in range(1000)]
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert len(txs) == 1000
    assert fake.count("GET", TX_PATH) == 2


async def test_fetch_all_deduplicates_by_reference(client, fake) -> None:
    fake.transactions = [transaction(f"R{i:05d}") for i in range(600)]
    # A new booking shifts the window: page 2 starts with a duplicate.
    fake.transactions.insert(500, transaction("R00499"))
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID)
    refs = [t.reference for t in txs]
    assert len(refs) == len(set(refs)) == 600


async def test_fetch_all_raises_if_server_ignores_paging_first(client, fake) -> None:
    """Wrong page index: raise instead of silently returning a partial list."""
    fake.transactions = [transaction(f"R{i:05d}") for i in range(1200)]
    fake.ignore_paging_first = True
    with pytest.raises(ResponseFormatError, match="page index"):
        await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert fake.count("GET", TX_PATH) == 2


async def test_fetch_all_checks_page_index_before_taking_rows(client, fake) -> None:
    fake.transactions = [transaction(f"R{i:05d}") for i in range(600)]
    taken: list[str] = []

    def wrong_page(request: httpx.Request) -> httpx.Response:
        values = [transaction(f"WRONG{i:03d}") for i in range(100)]
        return json_response(200, {"paging": {"index": 7, "matches": 600}, "values": values})

    def first_page(request: httpx.Request) -> httpx.Response:
        return json_response(
            200, {"paging": {"index": 0, "matches": 600}, "values": fake.transactions[:500]}
        )

    fake.push(f"GET {TX_PATH}", first_page, wrong_page)
    with pytest.raises(ResponseFormatError):
        taken = [t.reference for t in await client.fetch_all_booked_transactions(ACCOUNT_ID)]
    assert not any(ref.startswith("WRONG") for ref in taken)


async def test_fetch_all_repeated_pages_without_references_terminate(client, fake) -> None:
    """No paging info, paging-first ignored, empty references: must not grow forever."""
    fake.transactions = [transaction("", amount=f"-{i}.00") for i in range(500)]
    fake.ignore_paging_first = True
    fake.omit_paging = True
    fake.request_budget = len(fake.requests) + 20
    with pytest.raises(ResponseFormatError, match="no progress"):
        await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert fake.count("GET", TX_PATH) == 2


async def test_fetch_all_keeps_identical_rows_without_reference_within_a_page(client, fake) -> None:
    fake.transactions = [transaction(f"R{i:03d}") for i in range(10)] + [transaction("")] * 2
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert len(txs) == 12


async def test_fetch_all_has_a_hard_page_limit(client, fake, monkeypatch) -> None:
    from comdirect_client import client as client_module

    monkeypatch.setattr(client_module, "MAX_PAGES", 3)
    fake.transactions = [transaction(f"R{i:05d}") for i in range(2000)]
    with pytest.raises(ResponseFormatError, match="page limit"):
        await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert fake.count("GET", TX_PATH) == 3


async def test_fetch_all_without_matches_stops_on_short_page(client, fake) -> None:
    def page(request: httpx.Request) -> httpx.Response:
        first = int(request.url.params["paging-first"])
        values = [transaction(f"X{first + i:05d}") for i in range(500 if first == 0 else 7)]
        return json_response(200, {"values": values})

    fake.push(f"GET {TX_PATH}", page, page)
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert len(txs) == 507
    assert fake.count("GET", TX_PATH) == 2


async def test_fetch_all_advances_by_received_rows(client, fake) -> None:
    """A server that caps pages below 500 must not make us skip rows."""
    fake.transactions = [transaction(f"R{i:05d}") for i in range(250)]

    def capped(request: httpx.Request) -> httpx.Response:
        first = int(request.url.params["paging-first"])
        values = fake.transactions[first : first + 100]
        return json_response(200, {"paging": {"index": first, "matches": 250}, "values": values})

    fake.push(f"GET {TX_PATH}", capped, capped, capped)
    txs = await client.fetch_all_booked_transactions(ACCOUNT_ID)
    assert [t.reference for t in txs] == [f"R{i:05d}" for i in range(250)]


async def test_fetch_all_empty(client, fake) -> None:
    fake.transactions = []
    assert await client.fetch_all_booked_transactions(ACCOUNT_ID) == []


# ---------------------------------------------------------------------------
# Brokerage / messages / reports
# ---------------------------------------------------------------------------


async def test_depots_and_positions(client, fake) -> None:
    depots = await client.get_depots()
    assert depots[0].depotId == "DEPOT1"
    positions = await client.get_depot_positions("DEPOT1")
    assert positions[0].instrument is not None
    assert positions[0].currentPrice is not None
    assert positions[0].currentPrice.priceDateTime == datetime(2026, 3, 2, 16, 35, tzinfo=UTC)
    positions = await client.get_depot_positions(
        "DEPOT1", with_instrument=False, without_attributes="depot"
    )
    assert positions[0].instrument is None
    params = last(fake, "/api/brokerage/v3/depots/DEPOT1/positions").url.params
    assert "with-attr" not in params and params["without-attr"] == "depot"
    position = await client.get_depot_position("DEPOT1", "POS1")
    assert position.positionId == "POS1" and position.instrument is not None


async def test_depot_transactions_filters_use_swagger_names(client, fake) -> None:
    txs = await client.get_depot_transactions(
        "DEPOT1",
        wkn="000001",
        isin="DE0000000001",
        booking_status="BOTH",
        min_booking_date="-10d",
        max_booking_date=date(2026, 1, 31),
    )
    assert txs[0].bookingDate == date(2026, 2, 3)
    assert txs[0].businessDate == date(2026, 2, 2)
    params = dict(last(fake, "/api/brokerage/v3/depots/DEPOT1/transactions").url.params)
    assert params == {
        "wkn": "000001",
        "isin": "DE0000000001",
        "bookingStatus": "BOTH",
        "min-bookingDate": "-10d",
        "max-bookingDate": "2026-01-31",
    }


async def test_orders(client, fake) -> None:
    orders = await client.get_depot_orders("DEPOT1", isin="DE0000000001", wkn="000001", side="BUY")
    params = dict(last(fake, "/api/brokerage/depots/DEPOT1/v3/orders").url.params)
    assert params == {"isin": "DE0000000001", "wkn": "000001", "side": "BUY"}
    order = orders[0]
    assert [o.orderId for o in order.subOrders] == ["ORDER1-1", "ORDER1-2"]
    assert order.validity == date(2026, 3, 31)
    assert order.creationTimestamp == datetime(2026, 3, 2, 9, 0, 0, 123456, tzinfo=UTC)
    single = await client.get_order("ORDER1")
    assert single.executions[0].executionTimestamp is not None


async def test_instrument_lookup(client) -> None:
    instrument = await client.get_instrument("DE0000000001", with_attributes="staticData")
    assert instrument.staticData == {"currency": "EUR", "instrumentType": "SHARE"}
    with pytest.raises(NotFoundError, match="No instrument") as exc:
        await client.get_instrument("UNKNOWN")
    assert "UNKNOWN" not in str(exc.value)  # no input values in error texts


SECRET_VALUE = "DE00SECRET4711"


@pytest.mark.parametrize(
    ("route", "body", "call"),
    [
        (BALANCES, {"values": [{}]}, lambda c: c.get_account_balances()),
        (
            BALANCES,
            {"values": [{**balance(), "balance": {"value": SECRET_VALUE}}]},
            lambda c: c.get_account_balances(),
        ),
        (
            BALANCES,
            {"values": [{**balance(), "balance": {"value": "NaN", "unit": "EUR"}}]},
            lambda c: c.get_account_balances(),
        ),
        (
            f"GET {TX_PATH}",
            {"values": [{**transaction("R1"), "amount": {"value": SECRET_VALUE, "unit": "EUR"}}]},
            lambda c: c.get_transactions(ACCOUNT_ID),
        ),
        (
            f"GET {TX_PATH}",
            {"values": [{**transaction("R1"), "transactionType": SECRET_VALUE}]},
            lambda c: c.get_transactions(ACCOUNT_ID),
        ),
        ("GET /api/brokerage/clients/user/v3/depots", {"values": [{}]}, lambda c: c.get_depots()),
        (
            "GET /api/brokerage/v3/depots/DEPOT1/positions/POS1",
            {"depotId": "DEPOT1"},
            lambda c: c.get_depot_position("DEPOT1", "POS1"),
        ),
        (
            "GET /api/brokerage/v3/orders/ORDER1",
            {"orderId": "O", "executions": [{"executionId": "E", "executedQuantity": {"x": 1}}]},
            lambda c: c.get_order("ORDER1"),
        ),
        (
            "GET /api/messages/clients/user/v2/documents",
            {"values": [{"documentId": "D"}]},
            lambda c: c.get_documents(),
        ),
        (
            "GET /api/reports/participants/user/v1/allbalances",
            {"values": [{"productType": "ACCOUNT"}]},
            lambda c: c.get_all_balances(),
        ),
        (
            "GET /api/brokerage/v1/instruments/DE0000000001",
            {"values": [{"isin": SECRET_VALUE}]},
            lambda c: c.get_instrument("DE0000000001"),
        ),
    ],
)
async def test_malformed_items_raise_response_format_error(client, fake, route, body, call) -> None:
    fake.push(route, json_response(200, body))
    with pytest.raises(ResponseFormatError) as exc:
        await call(client)
    assert SECRET_VALUE not in str(exc.value)
    assert exc.value.__cause__ is None or SECRET_VALUE not in str(exc.value.__cause__)


async def test_documents(client, fake) -> None:
    docs = await client.get_documents(min_document_date="2026-01-01", paging_count=10)
    assert docs[0].documentId == "DOC1"
    params = last(fake, "/api/messages/clients/user/v2/documents").url.params
    assert params["min-documentDate"] == "2026-01-01" and params["paging-count"] == "10"
    content, ctype = await client.get_document_content("DOC1")
    assert content.startswith(b"%PDF") and ctype == "application/pdf"
    assert last(fake, "/api/messages/v2/documents/DOC1").headers["accept"] == (
        "application/pdf, text/html"
    )
    pre, pre_type = await client.get_document_content("DOC1", predocument=True)
    assert pre == b"<html>pre</html>" and pre_type.startswith("text/html")


async def test_document_json_error_body_is_never_returned_as_document(client, fake) -> None:
    fake.push(
        "GET /api/messages/v2/documents/DOC1",
        json_response(200, {"messages": [{"severity": "ERROR", "key": "document.gone"}]}),
    )
    with pytest.raises(ResponseFormatError) as exc:
        await client.get_document_content("DOC1")
    assert exc.value.message_keys == ["document.gone"]


@pytest.mark.parametrize(
    "content_type", ["application/json", "application/problem+json; charset=utf-8", "text/json"]
)
async def test_document_json_is_rejected_even_with_wildcard_accept(
    client, fake, content_type
) -> None:
    fake.push(
        "GET /api/messages/v2/documents/DOC1",
        httpx.Response(200, content=b'{"x": 1}', headers={"content-type": content_type}),
    )
    with pytest.raises(ResponseFormatError):
        await client.get_document_content("DOC1", accept="*/*")


async def test_document_wildcard_accept_returns_pdf(client, fake) -> None:
    fake.push(
        "GET /api/messages/v2/documents/DOC1",
        httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"}),
    )
    content, _ = await client.get_document_content("DOC1", accept="*/*")
    assert content == b"%PDF"


async def test_document_406(client) -> None:
    with pytest.raises(ValidationError) as exc:
        await client.get_document_content("DOC1", accept="application/json")
    assert exc.value.status_code == 406


async def test_document_401_is_retried_after_refresh(client, fake) -> None:
    fake.access_tokens.clear()
    content, _ = await client.get_document_content("DOC1")
    assert content.startswith(b"%PDF")


async def test_all_balances(client, fake) -> None:
    items = await client.get_all_balances(product_type="ACCOUNT", without_attributes="balance")
    assert items[0].productType == "ACCOUNT"
    params = last(fake, "/api/reports/participants/user/v1/allbalances").url.params
    assert params["productType"] == "ACCOUNT" and params["without-attr"] == "balance"


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


async def test_422_with_business_message_header(client, fake) -> None:
    info = (
        '{"messages":[{"severity":"ERROR","key":"paging.invalid",'
        '"message":"Der Paging-Parameter {0} mit dem Wert {1} ist ungültig",'
        '"args":{"0":"paging-count","1":501},"origin":["paging-count"]}]}'
    )
    fake.push(
        BALANCES,
        json_response(422, {}, {"x-http-response-info": urllib.parse.quote(info)}),
    )
    with pytest.raises(ValidationError) as exc:
        await client.get_account_balances()
    err = exc.value
    assert err.status_code == 422
    assert err.messages == [
        BusinessMessage(
            severity="ERROR",
            key="paging.invalid",
            message="Der Paging-Parameter {0} mit dem Wert {1} ist ungültig",
            origin=("paging-count",),
        )
    ]
    assert err.messages[0].args == {"0": "paging-count", "1": 501}
    # Args (request values) stay out of str()/repr().
    assert "501" not in str(err) and "501" not in repr(err.messages[0])
    assert "paging.invalid" in str(err)


async def test_422_with_business_message_body(client, fake) -> None:
    fake.push(
        BALANCES,
        json_response(
            422,
            {
                "code": "request.query.invalid",
                "messages": [{"severity": "ERROR", "key": "bookingStatus.invalid"}, "junk"],
            },
        ),
    )
    with pytest.raises(ValidationError) as exc:
        await client.get_account_balances()
    assert exc.value.message_keys == ["bookingStatus.invalid"]


@pytest.mark.parametrize(
    ("response", "exc_type"),
    [
        (json_response(500, {}), ServerError),
        (json_response(503, {}), ServerError),
        (json_response(404, {}), NotFoundError),
        (json_response(400, {}), ValidationError),
        (json_response(403, {}), ValidationError),
        (httpx.Response(302, headers={"location": "https://evil.example/"}), ResponseFormatError),
        (httpx.Response(204), ResponseFormatError),
        (
            httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
            ResponseFormatError,
        ),
        (
            httpx.Response(200, content=b"{broken", headers={"content-type": "application/json"}),
            ResponseFormatError,
        ),
        (json_response(200, {"novalues": []}), ResponseFormatError),
        (json_response(200, {"values": ["x"]}), ResponseFormatError),
        (json_response(200, []), ResponseFormatError),
    ],
)
async def test_status_and_shape_mapping(client, fake, response, exc_type) -> None:
    fake.push("GET /api/brokerage/clients/user/v3/depots", response)
    with pytest.raises(exc_type):
        await client.get_depots()


async def test_429_carries_retry_after(client, fake) -> None:
    fake.push(BALANCES, json_response(429, {}, {"Retry-After": "12"}))
    with pytest.raises(RateLimitError) as exc:
        await client.get_account_balances()
    assert exc.value.retry_after == 12
    assert exc.value.status_code == 429


async def test_429_http_date_retry_after(client, fake) -> None:
    fake.push(BALANCES, json_response(429, {}, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}))
    with pytest.raises(RateLimitError) as exc:
        await client.get_account_balances()
    assert exc.value.retry_after == 0


@pytest.mark.parametrize(
    ("error", "exc_type"),
    [
        (httpx.ReadTimeout("slow"), NetworkTimeoutError),
        (httpx.ConnectError("refused"), TransportError),
        (httpx.RemoteProtocolError("eof"), TransportError),
    ],
)
async def test_transport_errors(client, fake, error, exc_type) -> None:
    fake.push(BALANCES, error)
    with pytest.raises(exc_type) as exc:
        await client.get_account_balances()
    assert isinstance(exc.value, TransportError)
    assert ACCOUNT_ID not in str(exc.value)


async def test_get_order_requires_object(client, fake) -> None:
    fake.push("GET /api/brokerage/v3/orders/ORDER1", json_response(200, ["x"]))
    with pytest.raises(ResponseFormatError):
        await client.get_order("ORDER1")


# ---------------------------------------------------------------------------
# logout / close
# ---------------------------------------------------------------------------


async def test_logout_revokes_and_clears(fake: FakeComdirect, make_client, tmp_path) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    token = client._access_token
    assert path.exists()
    assert await client.logout() is True
    revoke = last(fake, "/oauth/revoke")
    assert revoke.method == "DELETE"
    assert revoke.headers["authorization"] == f"Bearer {token}"
    assert not client.is_authenticated()
    assert not path.exists()
    assert client._refresh_task is None or client._refresh_task.done()
    # Client is reusable after logout.
    await login(client)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (json_response(500, {}), False),
        (json_response(401, {}), False),  # not a confirmation
        (json_response(403, {}), False),
        (httpx.ConnectError("x"), False),
    ],
)
async def test_logout_always_clears_locally(client, fake, response, expected) -> None:
    fake.push("DELETE /oauth/revoke", response)
    assert await client.logout() is expected
    assert not client.is_authenticated()


async def test_logout_without_tokens(make_client, fake) -> None:
    client = make_client()
    assert await client.logout() is False
    assert fake.requests == []


async def test_close_is_idempotent_and_keeps_tokens(fake, make_client, tmp_path) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client.close()
    await client.close()
    assert path.exists()
    assert client._refresh_task is None or client._refresh_task.done()


async def test_close_does_not_close_injected_http_client(make_client) -> None:
    client = make_client()
    http = client._http_client
    await client.close()
    assert not http.is_closed


async def test_owned_http_client_is_closed() -> None:
    from comdirect_client import ComdirectClient

    client = ComdirectClient("id", "secret", "user", "pw")
    http = client._http_client
    async with client:
        pass
    assert http.is_closed


async def test_close_cancels_running_login(fake: FakeComdirect, make_client) -> None:
    fake.tan_statuses = ["PENDING"]
    client = make_client(tan_timeout_seconds=30)
    login_task = asyncio.ensure_future(client.authenticate())
    await asyncio.sleep(0.05)
    await client.close()
    with pytest.raises(ClientClosedError, match="closed during login"):
        await login_task


async def test_every_error_is_a_comdirect_api_error(client, fake) -> None:
    fake.push(BALANCES, httpx.ReadTimeout("x"))
    with pytest.raises(ComdirectAPIError):
        await client.get_account_balances()


async def test_token_expired_without_401_is_not_retried(client, fake) -> None:
    async def raise_expired(token: str) -> None:
        raise TokenExpiredError("custom")

    with pytest.raises(TokenExpiredError, match="custom"):
        await client._authorized(raise_expired)


async def test_closed_client_raises_library_error(client) -> None:
    await client.close()
    with pytest.raises(ComdirectAPIError, match="closed"):
        await client.get_account_balances()
    with pytest.raises(ComdirectAPIError, match="closed"):
        await client.authenticate()
    with pytest.raises(ComdirectAPIError, match="closed"):
        await client.logout()
