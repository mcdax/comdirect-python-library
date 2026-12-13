"""Async Python client for the comdirect banking API.

Instantiate :class:`ComdirectClient`, authenticate once (push-TAN), then call
the read endpoints: ``get_account_balances``, ``get_transactions``,
``fetch_all_booked_transactions``, the brokerage methods (``get_depots``,
``get_depot_positions``, ...), ``get_documents`` and ``get_all_balances``.
See the module docstring of :mod:`comdirect_client.client` for the
recommended lifecycle.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

from comdirect_client.client import ComdirectClient
from comdirect_client.exceptions import (
    AccountNotFoundError,
    AuthenticationError,
    BusinessMessage,
    ClientClosedError,
    ComdirectAPIError,
    NetworkTimeoutError,
    NotFoundError,
    RateLimitError,
    RefreshOutcomeUnknownError,
    ResponseFormatError,
    ServerError,
    SessionActivationError,
    TANTimeoutError,
    TokenExpiredError,
    TokenStorageError,
    TokenStorageLockedError,
    TransportError,
    ValidationError,
)
from comdirect_client.models import (
    Account,
    AccountBalance,
    AccountInformation,
    AmountValue,
    EnumText,
    Transaction,
)
from comdirect_client.models_brokerage import (
    Depot,
    DepotPosition,
    DepotTransaction,
    Execution,
    Instrument,
    Order,
    Price,
)
from comdirect_client.models_messages import Document, DocumentMetadata
from comdirect_client.models_reports import ProductBalance
from comdirect_client.remittance import ParsedRemittance
from comdirect_client.remittance import parse as parse_remittance_info
from comdirect_client.token_storage import TokenPersistence

try:
    # Single source of truth is pyproject.toml.
    __version__ = _dist_version("comdirect-client")
except PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0.0.0+unknown"

__all__ = [
    "__version__",
    # Client
    "ComdirectClient",
    # Exceptions
    "ComdirectAPIError",
    "AuthenticationError",
    "TANTimeoutError",
    "SessionActivationError",
    "TokenExpiredError",
    "RefreshOutcomeUnknownError",
    "ClientClosedError",
    "TransportError",
    "NetworkTimeoutError",
    "RateLimitError",
    "ResponseFormatError",
    "NotFoundError",
    "AccountNotFoundError",
    "ValidationError",
    "ServerError",
    "BusinessMessage",
    # Token persistence
    "TokenPersistence",
    "TokenStorageError",
    "TokenStorageLockedError",
    # Banking models
    "AccountBalance",
    "Account",
    "Transaction",
    "AmountValue",
    "EnumText",
    "AccountInformation",
    # Brokerage models
    "Depot",
    "DepotPosition",
    "DepotTransaction",
    "Execution",
    "Instrument",
    "Order",
    "Price",
    # Messages models
    "Document",
    "DocumentMetadata",
    # Reports models
    "ProductBalance",
    # Remittance parsing
    "ParsedRemittance",
    "parse_remittance_info",
]
