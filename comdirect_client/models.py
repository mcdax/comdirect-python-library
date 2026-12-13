"""Data classes for comdirect banking API responses.

These are plain dataclasses with a ``from_dict`` classmethod for JSON parsing.
No I/O, no side effects, no business logic beyond field extraction and type
conversion. The only exception is ``Transaction.remittance`` which lazily
parses ``remittanceInfo`` via :mod:`comdirect_client.remittance`.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from comdirect_client._redact import HIDE, MASK, redacted_repr
from comdirect_client.remittance import ParsedRemittance
from comdirect_client.remittance import parse as parse_remittance

_TIMESTAMP_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:[T ](?P<h>\d{2}):(?P<m>\d{2})(?::(?P<s>\d{2})(?:[.,](?P<frac>\d+))?)?)?"
    r"\s*(?P<tz>Z|[+-]\d{2}(?::?\d{2})?)?$"
)


def parse_api_date(value: Any) -> Optional[date]:
    """Parse a comdirect ``DateString`` (``YYYY-MM-DD``) into a ``date``.

    Accepts the plain string the live API sends as well as the
    ``{"date": "..."}`` wrapper the Swagger describes. Returns ``None`` for
    missing or invalid values (the Swagger explicitly warns that e.g.
    ``valutaDate`` can be ``2019-12-32``).
    """
    if isinstance(value, dict):
        value = value.get("date")
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10]) if len(value) >= 10 else None
    except ValueError:
        return None


def parse_api_timestamp(value: Any) -> Optional[datetime]:
    """Parse comdirect ``DateTimeString`` / ``TimestampString`` values.

    Handles ``YYYY-MM-DDThh:mm:ss[,.]fff…`` with ``Z``, ``±hh``, ``±hhmm`` or
    ``±hh:mm`` offsets (Python 3.9's ``fromisoformat`` cannot). The result is
    always normalized to UTC (``tzinfo=timezone.utc``); values without an
    offset are documented as UTC.
    Returns ``None`` for missing or unparseable values.
    """
    if isinstance(value, dict):
        value = value.get("timestamp") or value.get("dateTime") or value.get("date")
    if not isinstance(value, str):
        return None
    match = _TIMESTAMP_RE.match(value.strip())
    if not match:
        return None
    try:
        day = date.fromisoformat(match["date"])
        frac = (match["frac"] or "0")[:6].ljust(6, "0")
        tz = timezone.utc
        if match["tz"] and match["tz"] != "Z":
            raw_tz = match["tz"].replace(":", "")
            sign = -1 if raw_tz[0] == "-" else 1
            hours = int(raw_tz[1:3])
            minutes = int(raw_tz[3:5] or 0)
            tz = timezone(sign * timedelta(hours=hours, minutes=minutes))
        return datetime(
            day.year,
            day.month,
            day.day,
            int(match["h"] or 0),
            int(match["m"] or 0),
            int(match["s"] or 0),
            int(frac),
            tzinfo=tz,
        ).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


@dataclass
class AmountValue:
    """Monetary amount with currency/unit.

    Unit is usually an ISO-4217 code like ``EUR`` but may also be
    ``XXX`` (pieces), ``XXC`` (percent), etc.
    """

    value: Decimal
    unit: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AmountValue":
        raw, unit = data["value"], data["unit"]
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise TypeError("amount value must be a string or number")
        value = Decimal(str(raw)) if isinstance(raw, float) else Decimal(raw)
        if not value.is_finite():
            raise ValueError("amount value must be finite")
        if not isinstance(unit, str):
            raise TypeError("amount unit must be a string")
        return cls(value=value, unit=unit)


@dataclass
class EnumText:
    """Key/text pair used for enumerated values (account types, transaction
    categories, etc.).

    Match on ``key`` — it is stable across languages. ``text`` is the
    human-readable label returned by the API (English in practice, despite
    what the German PDF claims).
    """

    key: str
    text: str

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> "EnumText":
        return cls(key=data["key"], text=data["text"])


@dataclass
class AccountInformation:
    """Account details for the counterparty of a transaction (remitter,
    debtor or creditor).
    """

    holderName: str = field(metadata=HIDE)
    iban: Optional[str] = field(default=None, metadata=MASK)
    bic: Optional[str] = None

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AccountInformation":
        return cls(
            holderName=data["holderName"],
            iban=data.get("iban"),
            bic=data.get("bic"),
        )


@dataclass
class Account:
    """Master data for a comdirect account (Giro, Tagesgeld, etc.)."""

    accountId: str = field(metadata=MASK)
    accountDisplayId: str = field(metadata=MASK)
    currency: str
    clientId: str = field(metadata=MASK)
    accountType: EnumText
    iban: Optional[str] = field(default=None, metadata=MASK)
    bic: Optional[str] = None
    creditLimit: Optional[AmountValue] = None

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Account":
        return cls(
            accountId=data["accountId"],
            accountDisplayId=data["accountDisplayId"],
            currency=data["currency"],
            clientId=data["clientId"],
            accountType=EnumText.from_dict(data["accountType"]),
            iban=data.get("iban"),
            bic=data.get("bic"),
            creditLimit=(
                AmountValue.from_dict(data["creditLimit"]) if data.get("creditLimit") else None
            ),
        )


@dataclass
class AccountBalance:
    """Balance snapshot for a single account.

    ``account`` is ``None`` when the balances were requested with
    ``with_attributes=False`` (``without-attr=account``) — the API omits the
    master-data object in that case.
    """

    accountId: str = field(metadata=MASK)
    account: Optional[Account]
    balance: AmountValue
    balanceEUR: AmountValue
    availableCashAmount: AmountValue
    availableCashAmountEUR: AmountValue

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AccountBalance":
        return cls(
            accountId=data["accountId"],
            account=Account.from_dict(data["account"]) if data.get("account") else None,
            balance=AmountValue.from_dict(data["balance"]),
            balanceEUR=AmountValue.from_dict(data["balanceEUR"]),
            availableCashAmount=AmountValue.from_dict(data["availableCashAmount"]),
            availableCashAmountEUR=AmountValue.from_dict(data["availableCashAmountEUR"]),
        )


@dataclass
class Transaction:
    """A single account transaction (Kontoumsatz).

    ``remittanceInfo`` is kept as the raw API string. Use the ``remittance``
    property for the structured, SEPA-aware parse, or ``remittance_lines`` for
    the flat list of Buchungstext lines as shown in the banking web UI.

    ``bookingDate`` is a ``date``. ``valutaDate`` deliberately stays the raw
    string (as in 0.1.0): the Swagger warns it "could be an invalid date e.g.
    2019-12-32". Use :attr:`valuta_date` for a parsed ``date`` (``None`` if
    invalid).
    """

    bookingStatus: str
    reference: str = field(metadata=MASK)
    valutaDate: str
    newTransaction: bool
    amount: Optional[AmountValue] = None
    transactionType: Optional[EnumText] = None
    remittanceInfo: Optional[str] = field(default=None, metadata=HIDE)
    bookingDate: Optional[date] = None
    remitter: Optional[AccountInformation] = None
    debtor: Optional[AccountInformation] = None
    creditor: Optional[AccountInformation] = None
    endToEndReference: Optional[str] = field(default=None, metadata=HIDE)
    directDebitCreditorId: Optional[str] = field(default=None, metadata=MASK)
    directDebitMandateId: Optional[str] = field(default=None, metadata=MASK)

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Transaction":
        booking_date = parse_api_date(data.get("bookingDate"))
        amount = AmountValue.from_dict(data["amount"]) if data.get("amount") else None
        transaction_type = (
            EnumText.from_dict(data["transactionType"]) if data.get("transactionType") else None
        )
        remitter = AccountInformation.from_dict(data["remitter"]) if data.get("remitter") else None
        debtor = AccountInformation.from_dict(data["debtor"]) if data.get("debtor") else None
        creditor = AccountInformation.from_dict(data["creditor"]) if data.get("creditor") else None
        return cls(
            bookingStatus=data["bookingStatus"],
            reference=data["reference"],
            valutaDate=data["valutaDate"],
            newTransaction=data["newTransaction"],
            amount=amount,
            transactionType=transaction_type,
            remittanceInfo=data.get("remittanceInfo"),
            bookingDate=booking_date,
            remitter=remitter,
            debtor=debtor,
            creditor=creditor,
            endToEndReference=data.get("endToEndReference"),
            directDebitCreditorId=data.get("directDebitCreditorId"),
            directDebitMandateId=data.get("directDebitMandateId"),
        )

    @property
    def valuta_date(self) -> Optional[date]:
        """``valutaDate`` parsed as ``date``, or ``None`` if it is invalid."""
        return parse_api_date(self.valutaDate)

    @property
    def remittance(self) -> ParsedRemittance:
        """Lazily parse ``remittanceInfo`` into Buchungstext lines + SEPA
        metadata. See :mod:`comdirect_client.remittance` for the rules.

        Prefer this property over the top-level ``endToEndReference`` /
        ``directDebitCreditorId`` / ``directDebitMandateId`` fields: in live
        testing, the top-level fields are almost always ``None`` even when
        the remittanceInfo string embeds the same data.
        """
        return parse_remittance(self.remittanceInfo, self.bookingStatus)

    @property
    def remittance_lines(self) -> list[str]:
        """Flat list of Buchungstext lines as rendered by the banking web UI."""
        return self.remittance.buchungstext_lines
