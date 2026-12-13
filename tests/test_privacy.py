"""Model reprs must not leak personal data; attributes stay fully accessible."""

from datetime import timedelta

import pytest
from conftest import balance, transaction

from comdirect_client.models import (
    AccountBalance,
    AccountInformation,
    Transaction,
    parse_api_timestamp,
)
from comdirect_client.models_brokerage import (
    Depot,
    DepotPosition,
    DepotTransaction,
    Execution,
    Order,
)
from comdirect_client.models_messages import Document
from comdirect_client.models_reports import ProductBalance

IBAN = "DE89370400440532013000"
NAME = "Erika Mustermann"
PURPOSE = "Miete Wohnung Musterstrasse 12"
ID = "A1B2C3D4E5F60718293A4B5C6D7E8F90"


def _secrets_absent(text: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in text, secret


def test_account_balance_repr_masks_identifiers() -> None:
    data = balance(account_id=ID)
    data["account"]["iban"] = IBAN
    data["account"]["clientId"] = "C" + ID[1:]
    item = AccountBalance.from_dict(data)
    text = repr(item)
    _secrets_absent(text, IBAN, ID, "C" + ID[1:], "9999999999")
    assert "…8F90" in text  # masked suffix helps humans debugging
    assert "1000.50" in text  # amounts stay visible
    assert item.account is not None and item.account.iban == IBAN  # data untouched
    assert item.accountId == ID


def test_transaction_repr_hides_counterparty_and_purpose() -> None:
    data = transaction(ID)
    data.update(
        remittanceInfo=f"01{PURPOSE}",
        remitter={"holderName": NAME, "iban": IBAN, "bic": "COBADEFFXXX"},
        endToEndReference="E2E-" + ID,
        directDebitMandateId="MANDATE-" + ID,
        directDebitCreditorId="DE98ZZZ09999999999",
    )
    tx = Transaction.from_dict(data)
    text = repr(tx)
    _secrets_absent(text, IBAN, NAME, PURPOSE, ID, "DE98ZZZ09999999999")
    assert tx.remitter is not None and tx.remitter.holderName == NAME
    assert tx.remittanceInfo == f"01{PURPOSE}"
    assert NAME not in repr(AccountInformation(holderName=NAME, iban=IBAN))


@pytest.mark.parametrize(
    "obj",
    [
        Depot.from_dict(
            {
                "depotId": ID,
                "depotDisplayId": "1234567890",
                "clientId": ID,
                "defaultSettlementAccountId": ID,
                "settlementAccountIds": [ID],
            }
        ),
        DepotPosition.from_dict({"depotId": ID, "positionId": ID}),
        DepotTransaction.from_dict({"transactionId": ID}),
        Execution.from_dict({"executionId": ID}),
        Order.from_dict({"orderId": ID, "depotId": ID, "settlementAccountId": ID}),
        Document.from_dict({"documentId": ID, "name": f"Statement {NAME}", "mimeType": "x/y"}),
        ProductBalance.from_dict(
            {"productId": ID, "productType": "ACCOUNT", "balance": {"account": {"iban": IBAN}}}
        ),
    ],
    ids=lambda o: type(o).__name__,
)
def test_brokerage_message_report_reprs(obj) -> None:
    _secrets_absent(repr(obj), ID, IBAN, NAME, "1234567890")


def test_timestamps_with_offset_are_normalized_to_utc() -> None:
    value = parse_api_timestamp("2026-02-05T10:00:00+01:00")
    assert value is not None
    assert value.utcoffset() == timedelta(0)
    assert value.hour == 9


def test_parsed_remittance_repr_hides_purpose_and_references() -> None:
    from comdirect_client import ParsedRemittance

    parsed = ParsedRemittance(
        buchungstext_lines=[PURPOSE, NAME],
        end_to_end_reference="E2E-" + ID,
        mandate_reference="MANDATE-" + ID,
        creditor_id="DE98ZZZ09999999999",
    )
    _secrets_absent(repr(parsed), PURPOSE, NAME, ID, "DE98ZZZ09999999999")
    assert parsed.buchungstext_lines == [PURPOSE, NAME]


# Fields of exported models whose repr may show the raw value: amounts,
# dates, enums, flags, public instrument data, bank codes and nested models
# that have their own redacted repr. Every other field must be redacted.
_NOT_PERSONAL = {
    "BusinessMessage": {"severity", "key", "message", "origin"},
    "AccountBalance": {
        "account",
        "balance",
        "balanceEUR",
        "availableCashAmount",
        "availableCashAmountEUR",
    },
    "Account": {"currency", "accountType", "bic", "creditLimit"},
    "Transaction": {
        "bookingStatus",
        "valutaDate",
        "newTransaction",
        "amount",
        "transactionType",
        "bookingDate",
        "remitter",
        "debtor",
        "creditor",
    },
    "AmountValue": {"value", "unit"},
    "EnumText": {"key", "text"},
    "AccountInformation": {"bic"},
    "DepotPosition": {
        "wkn",
        "custodyType",
        "quantity",
        "availableQuantity",
        "currentPrice",
        "purchasePrice",
        "currentValue",
        "purchaseValue",
        "profitLossPurchaseAbs",
        "profitLossPurchaseRel",
        "profitLossPrevDayAbs",
        "profitLossPrevDayRel",
        "instrument",
        "version",
        "prevDayPrice",
        "prevDayValue",
    },
    "DepotTransaction": {
        "bookingStatus",
        "bookingDate",
        "settlementDate",
        "businessDate",
        "quantity",
        "instrumentId",
        "instrument",
        "executionPrice",
        "transactionValue",
        "transactionDirection",
        "transactionType",
        "fxRate",
    },
    "Execution": {"executionNumber", "executedQuantity", "executionPrice", "executionTimestamp"},
    "Instrument": {
        "instrumentId",
        "wkn",
        "isin",
        "mnemonic",
        "name",
        "shortName",
        "staticData",
        "orderDimensions",
        "fundsDistribution",
        "derivativeData",
    },
    "Order": {
        "creationTimestamp",
        "orderType",
        "orderStatus",
        "side",
        "instrumentId",
        "venueId",
        "quantity",
        "openQuantity",
        "cancelledQuantity",
        "executedQuantity",
        "limit",
        "triggerLimit",
        "validityType",
        "validity",
        "expectedValue",
        "executions",
        "version",
        "legNumber",
        "bestEx",
        "limitExtension",
        "tradingRestriction",
        "trailingLimitDistAbs",
        "trailingLimitDistRel",
        "subOrders",
        "instrument",
    },
    "Price": {"price", "priceDateTime", "quantity", "type"},
    "Document": {"mimeType", "dateCreation", "deletable", "advertisement", "documentMetaData"},
    "DocumentMetadata": {"archived", "alreadyRead", "predocumentExists", "dateRead"},
    "ProductBalance": {"productType", "clientConnectionType"},
}


def _exported_dataclasses() -> list[type]:
    import dataclasses

    import comdirect_client

    found = []
    for name in comdirect_client.__all__:
        obj = getattr(comdirect_client, name)
        if isinstance(obj, type) and dataclasses.is_dataclass(obj):
            found.append(obj)
    return found


@pytest.mark.parametrize("cls", _exported_dataclasses(), ids=lambda c: c.__name__)
def test_every_exported_model_redacts_personal_fields(cls: type) -> None:
    """Fill every field with a synthetic personal value; only fields that
    were reviewed as non-personal may show it in ``repr()``."""
    import dataclasses

    allowed = _NOT_PERSONAL.get(cls.__name__, set())
    obj = object.__new__(cls)
    sentinels = {}
    for f in dataclasses.fields(cls):
        value = f"PII-{f.name}-Erika-Mustermann-DE89370400440532013000"
        sentinels[f.name] = value
        object.__setattr__(obj, f.name, value)
    text = repr(obj)
    leaked = [name for name, value in sentinels.items() if value in text and name not in allowed]
    assert leaked == [], f"{cls.__name__} repr shows {leaked}"
    unknown = allowed - set(sentinels)
    assert unknown == set(), f"stale allow-list entries for {cls.__name__}: {unknown}"
