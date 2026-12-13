"""Helpers that keep identifiers and secrets out of logs and messages."""

import dataclasses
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


# Field metadata for dataclass models (see ``redacted_repr``).
MASK: dict[str, str] = {"redact": "mask"}  # repr shows only the last 4 characters
HIDE: dict[str, str] = {"redact": "hide"}  # repr shows "<redacted>"


def redacted_repr(self: object) -> str:
    """``__repr__`` for dataclass models that keeps personal data out of logs.

    Fields marked with :data:`MASK` show only their last four characters,
    fields marked with :data:`HIDE` are replaced by ``<redacted>``. The
    attributes themselves are untouched. Assign it in the class body
    (``__repr__ = redacted_repr``); ``@dataclass`` keeps an explicitly
    defined ``__repr__``.
    """
    parts = []
    for f in dataclasses.fields(self):  # type: ignore[arg-type]
        if not f.repr:
            continue
        value = getattr(self, f.name)
        mode = f.metadata.get("redact")
        if value is None or mode is None:
            text = repr(value)
        elif mode == "mask":
            text = repr(mask(value))
        else:
            text = "<redacted>"
        parts.append(f"{f.name}={text}")
    return f"{type(self).__name__}({', '.join(parts)})"
