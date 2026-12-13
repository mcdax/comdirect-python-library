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
