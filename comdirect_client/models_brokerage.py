"""Data classes for the ``/api/brokerage/*`` endpoints.

Models the read surface only (depots, positions, transactions, orders,
instruments). Order CRUD, quotes and the pre-validation / validation /
cost-indication flow are not wrapped.

Field set follows the official Swagger. ``from_dict`` tolerates missing
values. Date fields typed ``DateString`` in the Swagger are parsed to
``date``; ``DateTimeString`` / ``TimestampString`` fields to UTC-aware
``datetime`` (``None`` if absent or unparseable). Every model keeps the
complete source dict in ``raw`` (excluded from ``repr`` and comparisons), so
attributes requested via ``with-attr`` that are not modelled explicitly are
never lost.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

from comdirect_client._redact import HIDE, MASK, redacted_repr
from comdirect_client.models import AmountValue, EnumText, parse_api_date, parse_api_timestamp


def _amount(data: dict[str, Any], key: str) -> Optional[AmountValue]:
    value = data.get(key)
    return AmountValue.from_dict(value) if isinstance(value, dict) and value else None


def _obj(data: dict[str, Any], key: str) -> Optional[dict[str, Any]]:
    value = data.get(key)
    return dict(value) if isinstance(value, dict) else None


def _raw() -> Any:
    return field(default_factory=dict, repr=False, compare=False)


# ---------------------------------------------------------------------------
# Instrument (shared across depot positions, depot transactions and orders)
# ---------------------------------------------------------------------------


@dataclass
class Instrument:
    """Financial instrument (stock, ETF, derivative, etc.).

    ``staticData``, ``orderDimensions``, ``fundsDistribution`` and
    ``derivativeData`` are only filled when requested via ``with-attr`` and
    are kept as raw dicts.
    """

    instrumentId: str
    wkn: Optional[str] = None
    isin: Optional[str] = None
    mnemonic: Optional[str] = None
    name: Optional[str] = None
    shortName: Optional[str] = None
    staticData: Optional[dict[str, Any]] = None
    orderDimensions: Optional[dict[str, Any]] = None
    fundsDistribution: Optional[dict[str, Any]] = None
    derivativeData: Optional[dict[str, Any]] = None
    raw: dict[str, Any] = _raw()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Instrument":
        return cls(
            instrumentId=data["instrumentId"],
            wkn=data.get("wkn"),
            isin=data.get("isin"),
            mnemonic=data.get("mnemonic"),
            name=data.get("name"),
            shortName=data.get("shortName"),
            staticData=_obj(data, "staticData"),
            orderDimensions=_obj(data, "orderDimensions"),
            fundsDistribution=_obj(data, "fundsDistribution"),
            derivativeData=_obj(data, "derivativeData"),
            raw=dict(data),
        )


@dataclass
class Price:
    """Quoted price for an instrument at a point in time."""

    price: AmountValue
    priceDateTime: Optional[datetime] = None
    quantity: Optional[AmountValue] = None
    type: Optional[str] = None
    raw: dict[str, Any] = _raw()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Price":
        return cls(
            price=AmountValue.from_dict(data["price"]),
            priceDateTime=parse_api_timestamp(data.get("priceDateTime")),
            quantity=_amount(data, "quantity"),
            type=data.get("type"),
            raw=dict(data),
        )


# ---------------------------------------------------------------------------
# Depots and positions
# ---------------------------------------------------------------------------


@dataclass
class Depot:
    """Master data for a comdirect securities account."""

    depotId: str = field(metadata=MASK)
    depotDisplayId: str = field(metadata=MASK)
    clientId: str = field(metadata=MASK)
    defaultSettlementAccountId: Optional[str] = field(default=None, metadata=MASK)
    settlementAccountIds: list[str] = field(default_factory=list, metadata=HIDE)
    raw: dict[str, Any] = _raw()

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Depot":
        return cls(
            depotId=data["depotId"],
            depotDisplayId=data["depotDisplayId"],
            clientId=data["clientId"],
            defaultSettlementAccountId=data.get("defaultSettlementAccountId"),
            settlementAccountIds=list(data.get("settlementAccountIds") or []),
            raw=dict(data),
        )


@dataclass
class DepotPosition:
    """A single holding inside a depot."""

    depotId: str = field(metadata=MASK)
    positionId: str = field(metadata=MASK)
    wkn: Optional[str] = None
    custodyType: Optional[str] = None
    quantity: Optional[AmountValue] = None
    availableQuantity: Optional[AmountValue] = None
    currentPrice: Optional[Price] = None
    purchasePrice: Optional[AmountValue] = None
    currentValue: Optional[AmountValue] = None
    purchaseValue: Optional[AmountValue] = None
    profitLossPurchaseAbs: Optional[AmountValue] = None
    profitLossPurchaseRel: Optional[str] = None
    profitLossPrevDayAbs: Optional[AmountValue] = None
    profitLossPrevDayRel: Optional[str] = None
    instrument: Optional[Instrument] = None
    version: Optional[str] = None
    prevDayPrice: Optional[Price] = None
    prevDayValue: Optional[AmountValue] = None
    raw: dict[str, Any] = _raw()

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DepotPosition":
        return cls(
            depotId=data["depotId"],
            positionId=data["positionId"],
            wkn=data.get("wkn"),
            custodyType=data.get("custodyType"),
            quantity=_amount(data, "quantity"),
            availableQuantity=_amount(data, "availableQuantity"),
            currentPrice=(
                Price.from_dict(data["currentPrice"]) if data.get("currentPrice") else None
            ),
            purchasePrice=_amount(data, "purchasePrice"),
            currentValue=_amount(data, "currentValue"),
            purchaseValue=_amount(data, "purchaseValue"),
            profitLossPurchaseAbs=_amount(data, "profitLossPurchaseAbs"),
            profitLossPurchaseRel=data.get("profitLossPurchaseRel"),
            profitLossPrevDayAbs=_amount(data, "profitLossPrevDayAbs"),
            profitLossPrevDayRel=data.get("profitLossPrevDayRel"),
            instrument=(
                Instrument.from_dict(data["instrument"]) if data.get("instrument") else None
            ),
            version=data.get("version"),
            prevDayPrice=(
                Price.from_dict(data["prevDayPrice"]) if data.get("prevDayPrice") else None
            ),
            prevDayValue=_amount(data, "prevDayValue"),
            raw=dict(data),
        )


@dataclass
class DepotTransaction:
    """A buy / sell / transfer in a depot."""

    transactionId: str = field(metadata=MASK)
    bookingStatus: Optional[str] = None
    bookingDate: Optional[date] = None
    settlementDate: Optional[datetime] = None
    businessDate: Optional[date] = None
    quantity: Optional[AmountValue] = None
    instrumentId: Optional[str] = None
    instrument: Optional[Instrument] = None
    executionPrice: Optional[AmountValue] = None
    transactionValue: Optional[AmountValue] = None
    transactionDirection: Optional[str] = None  # IN / OUT
    transactionType: Optional[str] = None  # BUY / SELL / TRANSFER_IN / TRANSFER_OUT
    fxRate: Optional[dict[str, Any]] = None
    raw: dict[str, Any] = _raw()

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DepotTransaction":
        return cls(
            transactionId=data["transactionId"],
            bookingStatus=data.get("bookingStatus"),
            bookingDate=parse_api_date(data.get("bookingDate")),
            settlementDate=parse_api_timestamp(data.get("settlementDate")),
            businessDate=parse_api_date(data.get("businessDate")),
            quantity=_amount(data, "quantity"),
            instrumentId=data.get("instrumentId"),
            instrument=(
                Instrument.from_dict(data["instrument"]) if data.get("instrument") else None
            ),
            executionPrice=_amount(data, "executionPrice"),
            transactionValue=_amount(data, "transactionValue"),
            transactionDirection=data.get("transactionDirection"),
            transactionType=data.get("transactionType"),
            fxRate=_obj(data, "fxRate"),
            raw=dict(data),
        )


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


@dataclass
class Execution:
    """A single execution (fill) within an order."""

    executionId: str = field(metadata=MASK)
    executionNumber: Optional[int] = None
    executedQuantity: Optional[AmountValue] = None
    executionPrice: Optional[AmountValue] = None
    executionTimestamp: Optional[datetime] = None
    raw: dict[str, Any] = _raw()

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Execution":
        return cls(
            executionId=data["executionId"],
            executionNumber=data.get("executionNumber"),
            executedQuantity=_amount(data, "executedQuantity"),
            executionPrice=_amount(data, "executionPrice"),
            executionTimestamp=parse_api_timestamp(data.get("executionTimestamp")),
            raw=dict(data),
        )


@dataclass
class Order:
    """An order (market/limit/stop/...) with executions and sub-orders
    (legs of combination orders such as ``ONE_CANCELS_OTHER``)."""

    orderId: str = field(metadata=MASK)
    depotId: Optional[str] = field(default=None, metadata=MASK)
    settlementAccountId: Optional[str] = field(default=None, metadata=MASK)
    creationTimestamp: Optional[datetime] = None
    orderType: Optional[str] = None
    orderStatus: Optional[str] = None
    side: Optional[str] = None  # BUY / SELL
    instrumentId: Optional[str] = None
    venueId: Optional[str] = None
    quantity: Optional[AmountValue] = None
    openQuantity: Optional[AmountValue] = None
    cancelledQuantity: Optional[AmountValue] = None
    executedQuantity: Optional[AmountValue] = None
    limit: Optional[AmountValue] = None
    triggerLimit: Optional[AmountValue] = None
    validityType: Optional[str] = None
    validity: Optional[date] = None
    expectedValue: Optional[AmountValue] = None
    executions: list[Execution] = field(default_factory=list)
    quoteTicketId: Optional[str] = field(default=None, metadata=MASK)
    version: Optional[str] = None
    legNumber: Optional[int] = None
    bestEx: Optional[bool] = None
    quoteId: Optional[str] = field(default=None, metadata=MASK)
    limitExtension: Optional[str] = None
    tradingRestriction: Optional[str] = None
    trailingLimitDistAbs: Optional[AmountValue] = None
    trailingLimitDistRel: Optional[str] = None
    subOrders: list["Order"] = field(default_factory=list)
    instrument: Optional[Instrument] = None
    raw: dict[str, Any] = _raw()

    __repr__ = redacted_repr

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Order":
        return cls(
            orderId=data["orderId"],
            depotId=data.get("depotId"),
            settlementAccountId=data.get("settlementAccountId"),
            creationTimestamp=parse_api_timestamp(data.get("creationTimestamp")),
            orderType=data.get("orderType"),
            orderStatus=data.get("orderStatus"),
            side=data.get("side"),
            instrumentId=data.get("instrumentId"),
            venueId=data.get("venueId"),
            quantity=_amount(data, "quantity"),
            openQuantity=_amount(data, "openQuantity"),
            cancelledQuantity=_amount(data, "cancelledQuantity"),
            executedQuantity=_amount(data, "executedQuantity"),
            limit=_amount(data, "limit"),
            triggerLimit=_amount(data, "triggerLimit"),
            validityType=data.get("validityType"),
            validity=parse_api_date(data.get("validity")),
            expectedValue=_amount(data, "expectedValue"),
            executions=[Execution.from_dict(e) for e in (data.get("executions") or [])],
            quoteTicketId=data.get("quoteTicketId"),
            version=data.get("version"),
            legNumber=data.get("legNumber"),
            bestEx=data.get("bestEx"),
            quoteId=data.get("quoteId"),
            limitExtension=data.get("limitExtension"),
            tradingRestriction=data.get("tradingRestriction"),
            trailingLimitDistAbs=_amount(data, "trailingLimitDistAbs"),
            trailingLimitDistRel=data.get("trailingLimitDistRel"),
            subOrders=[Order.from_dict(o) for o in (data.get("subOrders") or [])],
            instrument=(
                Instrument.from_dict(data["instrument"]) if data.get("instrument") else None
            ),
            raw=dict(data),
        )


# ``EnumText`` re-exported for convenience — some brokerage dicts nest it.
__all__ = [
    "AmountValue",
    "Depot",
    "DepotPosition",
    "DepotTransaction",
    "EnumText",
    "Execution",
    "Instrument",
    "Order",
    "Price",
]
