"""The 5-step comdirect authentication flow as a plain async function.

This module knows nothing about ``ComdirectClient``, background tasks or
token storage. It takes an :class:`~comdirect_client.http_api.ApiContext`
plus credentials, walks steps 1-5 from ``COMDIRECT_API.md`` and returns the
final token set.

Only push-TAN (``P_TAN_PUSH``) is supported headlessly: we poll the URL from
``x-once-authentication-info.link.href`` until the status is
``AUTHENTICATED`` or the TAN timeout elapses. Other TAN types raise
``AuthenticationError``. The flow never retries on its own — every retry
would request a new TAN challenge, and five unanswered challenges lock the
online banking access (PDF §2.3).
"""

import asyncio
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from comdirect_client import http_api
from comdirect_client._redact import mask
from comdirect_client.exceptions import (
    AuthenticationError,
    RateLimitError,
    ServerError,
    TANTimeoutError,
    TransportError,
)

logger = logging.getLogger(__name__)

PUSH_TAN = "P_TAN_PUSH"
# Defaults for push-TAN polling. Override via ComdirectClient keyword
# arguments when the user is slow to approve on their phone.
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_POLL_TIMEOUT_SECONDS = 60
# Indirections so tests can drive the polling loop with a virtual clock
# without patching the global time/asyncio modules.
_monotonic = time.monotonic
_sleep = asyncio.sleep


@dataclass
class AuthResult:
    """Outcome of a successful authentication flow or token refresh."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int  # seconds until the access token expires


# Sync, or returning an awaitable that is awaited inline (keep it short: the
# login waits for it).
TanStatusCallback = Callable[[str, dict[str, Any]], None | Awaitable[None]]

# Server-supplied values are only echoed in exception texts if they look like
# the documented enum constants (no free text from the response).
_TAN_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_TAN_STATUS_RE = _TAN_TYPE_RE


async def perform_authentication(
    ctx: http_api.ApiContext,
    *,
    client_id: str,
    client_secret: str,
    username: str,
    password: str,
    tan_status_callback: TanStatusCallback | None = None,
    tan_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
    tan_poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    request_timeout_seconds: float = 30.0,
) -> AuthResult:
    """Run the full 5-step auth flow and return the banking-scope tokens.

    Raises ``AuthenticationError`` for unrecoverable failures (bad
    credentials, unsupported TAN type, malformed responses),
    ``TANTimeoutError`` if the push-TAN is not approved within
    ``tan_timeout_seconds``, ``SessionActivationError`` if step 4b fails and
    ``TransportError`` / ``RateLimitError`` / ``ServerError`` for transport
    or server problems outside the polling phase.
    """
    if tan_timeout_seconds <= 0 or tan_poll_interval_seconds <= 0:
        raise ValueError("TAN timeout and poll interval must be positive")
    if tan_poll_interval_seconds >= tan_timeout_seconds:
        raise ValueError("TAN poll interval must be shorter than the TAN timeout")

    # Step 1 — password grant → short-lived TWO_FACTOR token.
    step1 = await http_api.oauth_password(
        ctx,
        client_id=client_id,
        client_secret=client_secret,
        username=username,
        password=password,
    )
    initial_access_token = step1.access_token
    logger.debug("Step 1 OK: obtained TWO_FACTOR token")

    # Step 2 — fetch session UUID.
    session_uuid = await http_api.get_session_uuid(ctx, access_token=initial_access_token)
    logger.debug("Step 2 OK: session UUID retrieved")

    # Step 3 — trigger a push-TAN challenge.
    challenge = await http_api.create_tan_challenge(
        ctx, access_token=initial_access_token, session_uuid=session_uuid
    )
    tan_type = challenge.get("typ")
    challenge_id = challenge.get("id")
    if not isinstance(challenge_id, str) or not challenge_id or not isinstance(tan_type, str):
        raise AuthenticationError("TAN challenge response missing 'id' or 'typ'")
    logger.info("Step 3 OK: TAN challenge created (type=%s, id=%s)", tan_type, mask(challenge_id))

    # Push-TAN was requested in step 3; a server that still answers with
    # another method (push-TAN not available for this user) gets no polling
    # and no "requested" notification — there is nothing to approve.
    if tan_type != PUSH_TAN:
        shown = tan_type if _TAN_TYPE_RE.match(tan_type) else "<unrecognised>"
        raise AuthenticationError(
            f"Unsupported TAN type {shown}: only push-TAN ({PUSH_TAN}) is supported; "
            "set push-TAN as the preferred TAN method in the comdirect app"
        )

    await _notify_tan_status(
        tan_status_callback,
        "requested",
        {
            "tan_type": tan_type,
            "challenge_id": challenge_id,
            "timeout_seconds": tan_timeout_seconds,
        },
    )

    # Step 4 — wait for user approval.
    link = challenge.get("link")
    href = link.get("href") if isinstance(link, dict) else None
    if not isinstance(href, str) or not href:
        raise AuthenticationError(
            "Push-TAN challenge has no polling link — cannot wait for approval"
        )
    poll_url = http_api.resolve_server_link(ctx.base_url, href)

    await _wait_for_push_tan(
        ctx,
        access_token=initial_access_token,
        poll_url=poll_url,
        tan_type=tan_type,
        tan_status_callback=tan_status_callback,
        timeout_seconds=tan_timeout_seconds,
        poll_interval_seconds=tan_poll_interval_seconds,
        request_timeout_seconds=request_timeout_seconds,
    )

    # Step 4b — finalise session activation.
    await http_api.activate_session(
        ctx,
        access_token=initial_access_token,
        session_uuid=session_uuid,
        tan_challenge_id=challenge_id,
    )
    logger.debug("Step 4b OK: session activated")

    # Step 5 — exchange for banking-scope token.
    step5 = await http_api.oauth_secondary(
        ctx,
        client_id=client_id,
        client_secret=client_secret,
        initial_access_token=initial_access_token,
    )
    logger.debug("Step 5 OK: secondary token obtained")
    assert step5.refresh_token is not None  # enforced by require_refresh_token=True

    return AuthResult(
        access_token=step5.access_token,
        refresh_token=step5.refresh_token,
        expires_in=step5.expires_in,
    )


async def _wait_for_push_tan(
    ctx: http_api.ApiContext,
    *,
    access_token: str,
    poll_url: str,
    tan_type: str,
    tan_status_callback: TanStatusCallback | None,
    timeout_seconds: float,
    poll_interval_seconds: float,
    request_timeout_seconds: float,
) -> None:
    """Poll the push-TAN status endpoint until approved or timeout.

    Transient problems (transport errors, ``5xx``, ``429``) are retried
    until the deadline; ``429`` honours ``Retry-After``. Every other non-200
    answer aborts the flow. The deadline is hard: each poll is cancelled when
    the remaining TAN time is used up, and every answer is checked against
    the deadline again (a blocked event loop can keep the timeout from
    firing), so neither a hanging request nor an approval arriving after
    the deadline is accepted. A cancellation (``close()``/``logout()``)
    always stops the flow, even if a poll answered in the same moment
    (``asyncio.timeout``, not ``asyncio.wait_for``, which loses such a
    cancellation on Python 3.11).
    """
    logger.info("Waiting for push-TAN approval (timeout: %ss)", timeout_seconds)
    await _notify_tan_status(
        tan_status_callback,
        "pending",
        {"tan_type": tan_type, "timeout_seconds": timeout_seconds, "elapsed_seconds": 0},
    )

    start = _monotonic()
    deadline = start + timeout_seconds
    last_progress_report = 0
    delay = poll_interval_seconds
    while True:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            break
        await _sleep(min(delay, remaining))
        delay = poll_interval_seconds
        remaining = deadline - _monotonic()
        if remaining <= 0:
            break
        deadline_guard = asyncio.timeout(remaining)
        status: str | None
        try:
            async with deadline_guard:
                status = await http_api.poll_tan_status(
                    ctx,
                    access_token=access_token,
                    poll_url=poll_url,
                    timeout=min(request_timeout_seconds, remaining),
                )
        except TimeoutError:
            if not deadline_guard.expired():
                raise  # pragma: no cover - not raised by poll_tan_status
            break  # the TAN deadline passed while the poll was in flight
        except RateLimitError as e:
            logger.warning("TAN status poll rate limited; backing off")
            status = None
            if e.retry_after is not None:
                delay = max(poll_interval_seconds, e.retry_after)
        except (TransportError, ServerError) as e:
            logger.warning("Transient error while polling TAN status: %s", type(e).__name__)
            status = None
        if _monotonic() > deadline:
            break  # the poll blocked the event loop past the deadline (timeout could not fire)

        elapsed = int(_monotonic() - start)
        if status == "AUTHENTICATED":
            await _notify_tan_status(
                tan_status_callback, "approved", {"tan_type": tan_type, "elapsed_seconds": elapsed}
            )
            return
        if status is not None and status != "PENDING":
            shown = status if _TAN_STATUS_RE.match(status) else "<unrecognised>"
            raise AuthenticationError(f"Unexpected TAN status: {shown}")
        if elapsed // 10 > last_progress_report:
            last_progress_report = elapsed // 10
            logger.info("Still waiting for TAN approval (%ds elapsed)", elapsed)
            await _notify_tan_status(
                tan_status_callback,
                "pending",
                {
                    "tan_type": tan_type,
                    "timeout_seconds": timeout_seconds,
                    "elapsed_seconds": elapsed,
                    "remaining_seconds": max(0, int(timeout_seconds - elapsed)),
                },
            )

    await _notify_tan_status(
        tan_status_callback, "timeout", {"tan_type": tan_type, "timeout_seconds": timeout_seconds}
    )
    raise TANTimeoutError(f"TAN approval timed out after {timeout_seconds} seconds")


async def _notify_tan_status(
    callback: TanStatusCallback | None,
    status: str,
    data: dict[str, Any],
) -> None:
    """Invoke the TAN status callback if set (awaiting a returned awaitable);
    swallow any callback errors. A cancellation of the login still propagates."""
    if callback is None:
        return
    try:
        result = callback(status, data)
        if inspect.isawaitable(result):
            await result
    except Exception as e:  # noqa: BLE001 — don't let user code break auth
        logger.error("Error in TAN status callback: %s", type(e).__name__)
