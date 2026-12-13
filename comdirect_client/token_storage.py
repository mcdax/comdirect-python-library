"""Persist OAuth2 tokens to disk so a restarted process can skip the TAN flow.

File format (version 2)::

    {
      "format": "comdirect-client/tokens",
      "version": 2,
      "binding": "<sha256 hex of client_id, username and API origin>",
      "access_token": "...",
      "refresh_token": "...",
      "token_expiry": "2026-04-11T18:47:05.329571+00:00",
      "token_lifetime": 599,
      "refresh_outcome_unknown": false,
      "refresh_not_before": null
    }

* **Refresh state** — ``refresh_outcome_unknown`` (the last refresh of this
  refresh token may have been processed; the client does not resend it
  automatically) and ``refresh_not_before`` (UTC end of the shared retry
  block, e.g. from ``Retry-After``) survive a restart. Both are optional:
  files without them load with ``false`` / ``null``. Any other value than
  a missing field or ``false`` (also ``null``) counts as ``true`` (never
  resend by accident); a malformed ``refresh_not_before`` is ignored.
  :class:`~comdirect_client.ComdirectClient` writes ``true`` *before* it
  sends a refresh (write-ahead), so a crash mid-refresh is recognized.
* **Ranges** — ``token_expiry`` is normalized to UTC and must lie between
  1970 and 9000 (else the file counts as corrupt); a ``token_lifetime``
  outside 1..86400 s (the bound for ``expires_in``) is dropped.

* **Binding** — tokens are only loaded if the file was written for the same
  ``client_id``, username (Zugangsnummer) and normalized API origin. The
  binding is stored as a SHA-256 digest, so the file does not contain the
  username in clear text. Files with another binding, an unknown version or
  the unversioned 0.1.x layout are ignored (info log, no secrets) and the
  client falls back to a fresh login, which then overwrites the file.
* **Atomic, private writes** — a unique temp file is created next to the
  target with :func:`tempfile.mkstemp` (``O_EXCL``, mode ``0600``), written,
  ``fsync``-ed and moved into place with :func:`os.replace`; then the
  directory is ``fsync``-ed so the rename survives a crash. An I/O error of
  that directory ``fsync`` fails the save (:class:`TokenStorageError`, so a
  write-ahead fails and nothing is sent); only "not supported" (e.g.
  ``EINVAL`` on some filesystems, no ``O_DIRECTORY`` on Windows) is
  skipped. A symlink at the target path is replaced, never followed.
* **Safe reads** (POSIX) — the file is opened with ``O_NOFOLLOW``. Files that
  are not regular files, are owned by another user, or are readable/writable
  by group/others are *not* loaded (warning, then fresh login). We
  deliberately do not ``chmod`` them: such a file may already have leaked or
  been planted, and a new login rotates the tokens, which is the safe fix.
* **One user at a time** — :meth:`TokenPersistence.acquire_lock` takes an
  exclusive, non-blocking ``fcntl.flock`` on ``<file>.lock``. The client
  holds it from construction until :meth:`ComdirectClient.close`, so two
  processes (or two client instances) cannot share one token file. Sharing
  would make them refresh with the same single-use refresh token and log
  each other out. On platforms without ``fcntl`` (Windows) no lock is taken —
  do not share token files there.

* **Trusted directory** — the path is made absolute once at construction
  (the parent directory is resolved, the file name is not). Put the file in
  a directory that only your user can write to (e.g. mode ``0700``): whoever
  can write the directory can replace or delete the file between our checks.
  A FIFO or other special file at the token or lock path is rejected without
  blocking.

Tokens are stored in plain text — encrypt the containing volume if your
threat model needs it.
"""

import errno
import hashlib
import json
import logging
import os
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, Optional

from comdirect_client.exceptions import TokenStorageError, TokenStorageLockedError

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

FILE_FORMAT = "comdirect-client/tokens"
FILE_VERSION = 2
# Plausible range for a stored expiry; keeps date arithmetic overflow-free.
_MIN_EXPIRY = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_EXPIRY = datetime(9000, 1, 1, tzinfo=timezone.utc)
# Same bound as for ``expires_in`` in HTTP responses (http_api.MAX_EXPIRES_IN).
_MAX_LIFETIME = 86_400

__all__ = [
    "FILE_FORMAT",
    "FILE_VERSION",
    "TokenPersistence",
    "TokenStorageError",
    "TokenStorageLockedError",
    "make_binding",
]


def make_binding(client_id: str, username: str, api_origin: str) -> str:
    """Return the binding digest for ``client_id`` / ``username`` / origin."""
    material = json.dumps([FILE_FORMAT, client_id, username, api_origin.lower()])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class TokenPersistence:
    """Read/write OAuth2 tokens from/to a JSON file.

    Passing ``storage_path=None`` turns persistence off — every method
    becomes a no-op and ``load_tokens`` returns ``None``.

    ``binding`` (keyword-only) is the digest from :func:`make_binding`.
    :class:`~comdirect_client.ComdirectClient` always passes one; standalone
    users who omit it only read files that were also written without one.
    """

    def __init__(
        self, storage_path: Optional[str] = None, *, binding: Optional[str] = None
    ) -> None:
        self.storage_path: Optional[Path] = None
        self._binding = binding
        self._lock_file: Optional[IO[bytes]] = None
        # Lifetime (expires_in) and refresh state of the most recently
        # loaded/saved token (see module docstring).
        self.last_token_lifetime: Optional[int] = None
        self.last_refresh_outcome_unknown = False
        self.last_refresh_not_before: Optional[datetime] = None
        if storage_path is None:
            return

        path = Path(storage_path)
        if path.name in ("", ".", ".."):
            raise TokenStorageError("Token storage path must name a file")
        # Resolve the directory once, so a later chdir cannot redirect reads,
        # writes or deletes. The file name itself is not resolved: a symlink
        # at the target is never followed (see module docstring).
        try:
            parent = path.parent.resolve(strict=True)
        except (OSError, RuntimeError):
            parent = None
        if parent is None or not parent.is_dir():
            raise TokenStorageError(
                f"Token storage directory does not exist: {path.parent.absolute()}"
            )
        self.storage_path = parent / path.name
        logger.debug("Token persistence enabled at: %s", self.storage_path)

    # ------------------------------------------------------------------
    # Locking
    # ------------------------------------------------------------------

    @property
    def lock_path(self) -> Optional[Path]:
        if self.storage_path is None:
            return None
        return self.storage_path.with_name(self.storage_path.name + ".lock")

    def acquire_lock(self) -> None:
        """Take an exclusive lock on ``<file>.lock`` (no-op without fcntl).

        Raises :class:`TokenStorageLockedError` if another instance or
        process holds it.
        """
        lock_path = self.lock_path
        if lock_path is None or self._lock_file is not None:
            return
        if fcntl is None:  # pragma: no cover - Windows
            logger.debug("fcntl unavailable; token file is not locked")
            return
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as e:
            raise TokenStorageError(f"Cannot open token lock file {lock_path}: {e}") from e
        try:
            is_regular = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:  # pragma: no cover - fstat on a fresh fd
            is_regular = False
        if not is_regular:
            os.close(fd)
            raise TokenStorageError(f"Token lock file {lock_path} is not a regular file")
        lock_file = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            lock_file.close()
            raise TokenStorageLockedError(
                f"Token file {self.storage_path} is in use by another client or process"
            ) from e
        self._lock_file = lock_file

    def release_lock(self) -> None:
        """Release the lock taken by :meth:`acquire_lock` (idempotent)."""
        lock_file, self._lock_file = self._lock_file, None
        if lock_file is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()

    # ------------------------------------------------------------------
    # Save / load / clear
    # ------------------------------------------------------------------

    def save_tokens(
        self,
        access_token: str,
        refresh_token: str,
        token_expiry: datetime,
        *,
        token_lifetime: Optional[int] = None,
        refresh_outcome_unknown: bool = False,
        refresh_not_before: Optional[datetime] = None,
    ) -> None:
        """Write tokens atomically with mode ``0600``. No-op if disabled."""
        if self.storage_path is None:
            return
        token_expiry = _as_utc(token_expiry)
        document: dict[str, Any] = {
            "format": FILE_FORMAT,
            "version": FILE_VERSION,
            "binding": self._binding,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_expiry": token_expiry.isoformat(),
            "token_lifetime": token_lifetime,
            "refresh_outcome_unknown": bool(refresh_outcome_unknown),
            "refresh_not_before": (
                _as_utc(refresh_not_before).isoformat() if refresh_not_before else None
            ),
        }
        payload = json.dumps(document).encode("utf-8")
        directory = self.storage_path.parent
        tmp_name: Optional[str] = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=directory, prefix=f".{self.storage_path.name}.", suffix=".tmp"
            )
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.storage_path)
            tmp_name = None
            # If this fails, the new content may already be visible but is
            # not durable: report the save as failed (a write-ahead then
            # sends nothing; its "unknown" mark on disk errs on the safe side).
            _fsync_directory(directory)
        except OSError as e:
            raise TokenStorageError(f"Failed to save tokens to {self.storage_path}: {e}") from e
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self.last_token_lifetime = token_lifetime
        self.last_refresh_outcome_unknown = bool(refresh_outcome_unknown)
        self.last_refresh_not_before = refresh_not_before
        logger.debug("Tokens saved to %s", self.storage_path.name)

    def load_tokens(self) -> Optional[tuple[str, str, datetime]]:
        """Read tokens from disk.

        Returns ``None`` if persistence is disabled, the file does not exist,
        or the file must not be used (outdated format, other binding, unsafe
        permissions/owner). Returns ``(access_token, refresh_token,
        token_expiry)`` even for expired tokens — the refresh token may still
        be valid; lifetime and refresh state are left in the ``last_*``
        attributes. Raises :class:`TokenStorageError` for corrupt or unreadable
        files.
        """
        if self.storage_path is None:
            return None
        raw = self._read_file()
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise TokenStorageError(
                f"Token file is corrupted (invalid JSON) at {self.storage_path}: {e}"
            ) from e
        if not isinstance(data, dict):
            raise TokenStorageError(f"Token file {self.storage_path} is not a JSON object")

        if data.get("format") != FILE_FORMAT or data.get("version") != FILE_VERSION:
            logger.info(
                "Ignoring token file %s: unsupported or outdated format; a new login is required",
                self.storage_path.name,
            )
            return None
        if data.get("binding") != self._binding:
            logger.info(
                "Ignoring token file %s: written for a different client_id, username or "
                "API origin; a new login is required",
                self.storage_path.name,
            )
            return None

        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        if not isinstance(access_token, str) or not access_token:
            raise TokenStorageError(f"Token file {self.storage_path} has no access_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise TokenStorageError(f"Token file {self.storage_path} has no refresh_token")
        try:
            token_expiry = datetime.fromisoformat(str(data.get("token_expiry")))
        except ValueError as e:
            raise TokenStorageError(
                f"Token file {self.storage_path} has invalid datetime format: {e}"
            ) from e
        try:
            token_expiry = _as_utc(token_expiry).astimezone(timezone.utc)
        except (OverflowError, ValueError):
            token_expiry = _MIN_EXPIRY - timedelta(days=1)  # rejected below
        if not _MIN_EXPIRY <= token_expiry <= _MAX_EXPIRY:
            raise TokenStorageError(f"Token file {self.storage_path} has token_expiry out of range")
        lifetime = data.get("token_lifetime")
        self.last_token_lifetime = (
            lifetime
            if isinstance(lifetime, int)
            and not isinstance(lifetime, bool)
            and 0 < lifetime <= _MAX_LIFETIME
            else None
        )
        # Only a missing field or ``false`` is a known outcome (module docstring).
        self.last_refresh_outcome_unknown = data.get("refresh_outcome_unknown", False) is not False
        try:
            self.last_refresh_not_before = _as_utc(
                datetime.fromisoformat(data["refresh_not_before"])
            )
        except (KeyError, TypeError, ValueError):
            self.last_refresh_not_before = None

        if token_expiry <= datetime.now(timezone.utc):
            logger.info("Loaded access token is expired; the refresh token may still be valid")
        else:
            logger.debug("Tokens loaded from storage")
        return access_token, refresh_token, token_expiry

    def clear_tokens(self) -> None:
        """Delete the token file. No-op if persistence is disabled.

        Raises :class:`TokenStorageError` if the file exists but cannot be
        deleted, so callers that promise a complete cleanup (``logout()``)
        can report it.
        """
        if self.storage_path is None:
            return
        try:
            os.unlink(self.storage_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise TokenStorageError(
                f"Failed to delete token file {self.storage_path}: {e.strerror or type(e).__name__}"
            ) from e
        logger.debug("Token storage cleared: %s", self.storage_path.name)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _read_file(self) -> Optional[bytes]:
        assert self.storage_path is not None
        # O_NONBLOCK: opening a FIFO planted at the path must not hang; the
        # fstat check below then rejects it. No effect on regular files.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.storage_path, flags)
        except FileNotFoundError:
            return None
        except OSError as e:
            if self.storage_path.is_symlink():
                logger.warning("Not loading token file %s: it is a symlink", self.storage_path.name)
                return None
            raise TokenStorageError(f"Failed to read tokens from {self.storage_path}: {e}") from e
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                logger.warning(
                    "Not loading token file %s: not a regular file", self.storage_path.name
                )
                return None
            if hasattr(os, "getuid"):
                if st.st_uid != os.getuid():
                    logger.warning(
                        "Not loading token file %s: owned by another user", self.storage_path.name
                    )
                    return None
                if st.st_mode & 0o077:
                    logger.warning(
                        "Not loading token file %s: permissions %o are too open (expected 600); "
                        "a new login will rewrite it with 600",
                        self.storage_path.name,
                        stat.S_IMODE(st.st_mode),
                    )
                    return None
            chunks = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        except OSError as e:
            raise TokenStorageError(f"Failed to read tokens from {self.storage_path}: {e}") from e
        finally:
            os.close(fd)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


# errno values that mean "directories cannot be fsync-ed here" (the platform
# or filesystem does not support it, e.g. EINVAL on some network/FUSE file
# systems, EBADF where a read-only directory descriptor cannot be synced).
# There is nothing more we could do, so these are skipped. Every other error
# (EIO, ENOSPC, EROFS, EDQUOT, EACCES, ...) means the rename may not be
# durable and is raised.
_DIR_FSYNC_UNSUPPORTED = frozenset(
    code
    for code in (
        errno.EINVAL,
        errno.EBADF,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)


def _fsync_directory(directory: Path) -> None:
    """fsync the directory after ``os.replace`` so the new entry is durable.

    Raises :class:`OSError` on real I/O errors: a token file whose rename can
    be lost in a crash could bring back an older state without the
    write-ahead mark, so the save must fail. Only "not supported" is
    ignored (see ``_DIR_FSYNC_UNSUPPORTED``).
    """
    if not hasattr(os, "O_DIRECTORY"):  # pragma: no cover - Windows: no directory fsync
        return
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        if e.errno in _DIR_FSYNC_UNSUPPORTED:
            logger.debug("Directory fsync not supported here (errno %s)", e.errno)
            return
        raise
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in _DIR_FSYNC_UNSUPPORTED:
            raise
        logger.debug("Directory fsync not supported here (errno %s)", e.errno)
    finally:
        os.close(fd)
