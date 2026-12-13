"""Exception hierarchy for the comdirect client.

Every exception raised by this library derives from :class:`ComdirectAPIError`
(including :class:`TokenStorageError`), so ``except ComdirectAPIError`` is a
complete catch-all for library failures.

::

    ComdirectAPIError
    ├── AuthenticationError
    ├── TANTimeoutError
    ├── SessionActivationError
    ├── TokenExpiredError
    ├── RefreshOutcomeUnknownError
    ├── ClientClosedError
    ├── TransportError
    │   └── NetworkTimeoutError
    ├── RateLimitError
    ├── ResponseFormatError
    ├── NotFoundError
    │   └── AccountNotFoundError
    ├── ValidationError
    ├── ServerError
    └── TokenStorageError
        └── TokenStorageLockedError

API errors carry the HTTP ``status_code`` (if there was a response) and the
structured :class:`BusinessMessage` entries comdirect returned in the
``x-http-response-info`` header or the error body.
"""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class BusinessMessage:
    """One entry of comdirect's ``BusinessMessage`` error format (PDF §1.4).

    ``key`` is the stable, machine-readable identifier — branch on it.
    ``message`` is the (usually German) message *template* with ``{0}``
    placeholders. ``args`` holds the placeholder values; they can echo request
    values back, so they are excluded from ``repr()`` and from exception
    messages to keep them out of logs.
    """

    severity: str
    key: str
    message: str = ""
    origin: tuple[str, ...] = ()
    args: dict[str, Any] = field(default_factory=dict, repr=False, compare=False, hash=False)

    @classmethod
    def from_dict(cls, data: Any) -> Optional["BusinessMessage"]:
        """Build from an API dict. Returns ``None`` for malformed entries."""
        if not isinstance(data, dict):
            return None
        key = data.get("key")
        if not isinstance(key, str) or not key:
            return None
        severity = data.get("severity")
        message = data.get("message")
        origin = data.get("origin")
        args = data.get("args")
        return cls(
            severity=severity if isinstance(severity, str) else "",
            key=key,
            message=message if isinstance(message, str) else "",
            origin=tuple(str(o) for o in origin) if isinstance(origin, list) else (),
            args=dict(args) if isinstance(args, dict) else {},
        )


class ComdirectAPIError(Exception):
    """Base exception for all errors raised by this library."""

    def __init__(
        self,
        message: str = "",
        *,
        status_code: Optional[int] = None,
        messages: Optional[list[BusinessMessage]] = None,
    ) -> None:
        self.status_code = status_code
        self.messages: list[BusinessMessage] = list(messages or [])
        if self.messages:
            keys = ", ".join(m.key for m in self.messages)
            message = f"{message} [{keys}]" if message else f"[{keys}]"
        super().__init__(message)

    @property
    def message_keys(self) -> list[str]:
        """The ``key`` of every attached :class:`BusinessMessage`."""
        return [m.key for m in self.messages]


class AuthenticationError(ComdirectAPIError):
    """Authentication failed (bad credentials, unexpected auth response, ...)."""


class TANTimeoutError(ComdirectAPIError):
    """The push-TAN was not approved within the configured timeout."""


class SessionActivationError(ComdirectAPIError):
    """Activating the session-TAN (step 4b) failed."""


class TokenExpiredError(ComdirectAPIError):
    """No usable access token: not authenticated, refresh token rejected, or
    the API kept answering ``401`` after a refresh."""


class RefreshOutcomeUnknownError(ComdirectAPIError):
    """A token refresh may or may not have been processed by the server
    (read timeout, connection lost after sending, ``5xx``, ``408`` or a
    malformed ``200`` answer).

    comdirect refresh tokens are single-use, so the server may already have
    rotated the token; the client therefore does **not** resend it
    automatically. The tokens are kept, the access token is used while it is
    still valid and the reauth callback runs with
    ``"refresh_outcome_unknown"``. Call :meth:`ComdirectClient.refresh_token`
    to resend it explicitly (a rotated token then fails with
    :class:`TokenExpiredError`) or :meth:`ComdirectClient.authenticate`.
    The original error is available as ``__cause__``.
    """


class ClientClosedError(ComdirectAPIError):
    """The client was closed with :meth:`ComdirectClient.close`."""


class TransportError(ComdirectAPIError):
    """The request could not be completed at the transport level
    (connection refused, TLS failure, protocol error, ...).

    ``request_sent`` is ``False`` only when the failure happened before the
    request could reach the server (connect error / connect or pool timeout).
    When it is ``True`` the server may have processed the request.
    """

    def __init__(
        self,
        message: str = "",
        *,
        request_sent: bool = True,
        status_code: Optional[int] = None,
        messages: Optional[list[BusinessMessage]] = None,
    ) -> None:
        super().__init__(message, status_code=status_code, messages=messages)
        self.request_sent = request_sent


class NetworkTimeoutError(TransportError):
    """A request timed out."""


class RateLimitError(ComdirectAPIError):
    """The API answered ``429 Too Many Requests``.

    ``retry_after`` is the delay in seconds from the ``Retry-After`` header,
    or ``None`` if the server did not send a usable value.
    """

    def __init__(
        self,
        message: str = "",
        *,
        retry_after: Optional[float] = None,
        status_code: Optional[int] = 429,
        messages: Optional[list[BusinessMessage]] = None,
    ) -> None:
        super().__init__(message, status_code=status_code, messages=messages)
        self.retry_after = retry_after


class ResponseFormatError(ComdirectAPIError):
    """The API answered with an unexpected status, content type or body shape."""


class NotFoundError(ComdirectAPIError):
    """The requested resource does not exist (``404`` or an empty lookup)."""


class AccountNotFoundError(NotFoundError):
    """The requested account does not exist (``404`` on account endpoints)."""


class ValidationError(ComdirectAPIError):
    """The API rejected the request parameters (``422`` / other ``4xx``)."""


class ServerError(ComdirectAPIError):
    """The API answered with a ``5xx`` status."""


class TokenStorageError(ComdirectAPIError):
    """Reading, writing or locking the token file failed."""


class TokenStorageLockedError(TokenStorageError):
    """The token file is in use by another client instance or process."""
