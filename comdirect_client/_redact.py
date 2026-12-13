"""Helpers that keep identifiers and secrets out of logs and messages."""

from typing import Optional


def mask(value: Optional[object], keep: int = 4) -> str:
    """Return ``value`` with everything but the last ``keep`` characters hidden.

    >>> mask("CEF00034159E45A1B640702A22632341")
    '…2341'
    >>> mask("abc")
    '…'
    >>> mask(None)
    '<none>'
    """
    if value is None:
        return "<none>"
    text = str(value)
    if len(text) <= keep * 2:
        return "…"
    return "…" + text[-keep:]
