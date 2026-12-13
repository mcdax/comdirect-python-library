"""Token file: versioned/bound format, atomic private writes, safe reads, locking."""

import errno
import json
import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from comdirect_client.exceptions import (
    ComdirectAPIError,
    TokenStorageError,
    TokenStorageLockedError,
)
from comdirect_client.token_storage import FILE_FORMAT, FILE_VERSION, TokenPersistence, make_binding

CLIENT_ID = "test-client-id"
USERNAME = "12345678"
BINDING = make_binding(CLIENT_ID, USERNAME, "https://api.comdirect.de")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "tokens.json"


def store(path: Path, binding: str = BINDING) -> TokenPersistence:
    return TokenPersistence(str(path), binding=binding)


def write_raw(path: Path, data: object, mode: int = 0o600) -> None:
    path.write_text(json.dumps(data))
    os.chmod(path, mode)


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------


def test_disabled_persistence_is_noop() -> None:
    p = TokenPersistence(None)
    assert p.storage_path is None
    p.save_tokens("a", "r", utc_now())
    assert p.load_tokens() is None
    p.clear_tokens()
    p.acquire_lock()
    p.release_lock()


def test_missing_directory() -> None:
    with pytest.raises(TokenStorageError, match="does not exist"):
        TokenPersistence("/nonexistent/directory/tokens.json")


def test_token_storage_error_is_library_error() -> None:
    assert issubclass(TokenStorageError, ComdirectAPIError)
    assert issubclass(TokenStorageLockedError, TokenStorageError)


def test_roundtrip(path: Path) -> None:
    expiry = utc_now() + timedelta(hours=1)
    p = store(path)
    p.save_tokens("access-1", "refresh-1", expiry, token_lifetime=599)
    loaded = store(path).load_tokens()
    assert loaded is not None
    assert loaded[0] == "access-1" and loaded[1] == "refresh-1"
    assert loaded[2] == expiry
    data = json.loads(path.read_text())
    assert data["format"] == FILE_FORMAT and data["version"] == FILE_VERSION
    assert data["binding"] == BINDING
    assert data["token_lifetime"] == 599
    assert USERNAME not in path.read_text()


def test_naive_expiry_is_stored_as_utc(path: Path) -> None:
    store(path).save_tokens("a", "r", datetime(2030, 1, 1, 12, 0))
    loaded = store(path).load_tokens()
    assert loaded is not None and loaded[2].tzinfo is not None


def test_expired_tokens_are_still_returned(path: Path, caplog) -> None:
    caplog.set_level("INFO")
    store(path).save_tokens("a", "r", utc_now() - timedelta(hours=1))
    assert store(path).load_tokens() is not None
    assert "expired" in caplog.text


def test_missing_file(path: Path) -> None:
    assert store(path).load_tokens() is None


def test_clear(path: Path) -> None:
    p = store(path)
    p.save_tokens("a", "r", utc_now())
    p.clear_tokens()
    assert not path.exists()
    p.clear_tokens()  # idempotent


# ---------------------------------------------------------------------------
# Format / binding
# ---------------------------------------------------------------------------


def test_legacy_unversioned_file_is_ignored(path: Path, caplog) -> None:
    caplog.set_level("INFO")
    write_raw(
        path,
        {"access_token": "a", "refresh_token": "r", "token_expiry": utc_now().isoformat()},
    )
    assert store(path).load_tokens() is None
    assert "outdated format" in caplog.text
    assert "a" not in [r.getMessage() for r in caplog.records]


def test_future_version_is_ignored(path: Path) -> None:
    write_raw(path, {"format": FILE_FORMAT, "version": 99, "binding": BINDING})
    assert store(path).load_tokens() is None


@pytest.mark.parametrize(
    "other",
    [
        make_binding("other-client", USERNAME, "https://api.comdirect.de"),
        make_binding(CLIENT_ID, "87654321", "https://api.comdirect.de"),
        make_binding(CLIENT_ID, USERNAME, "https://sandbox.example"),
    ],
)
def test_other_binding_is_ignored(path: Path, other: str, caplog) -> None:
    caplog.set_level("INFO")
    store(path, binding=other).save_tokens("access-x", "refresh-x", utc_now())
    assert store(path).load_tokens() is None
    assert "different client_id" in caplog.text
    assert "access-x" not in caplog.text


def test_binding_is_case_insensitive_for_origin() -> None:
    assert make_binding("c", "u", "https://API.comdirect.de") == make_binding(
        "c", "u", "https://api.comdirect.de"
    )


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("{ invalid json", "invalid JSON"),
        ("[1, 2]", "not a JSON object"),
    ],
)
def test_corrupt_file(path: Path, content: str, match: str) -> None:
    path.write_text(content)
    os.chmod(path, 0o600)
    with pytest.raises(TokenStorageError, match=match):
        store(path).load_tokens()


@pytest.mark.parametrize(
    ("patch", "match"),
    [
        ({"access_token": ""}, "no access_token"),
        ({"refresh_token": None}, "no refresh_token"),
        ({"token_expiry": "not-a-date"}, "invalid datetime"),
    ],
)
def test_invalid_fields(path: Path, patch: dict, match: str) -> None:
    data = {
        "format": FILE_FORMAT,
        "version": FILE_VERSION,
        "binding": BINDING,
        "access_token": "a",
        "refresh_token": "r",
        "token_expiry": utc_now().isoformat(),
        **patch,
    }
    write_raw(path, data)
    with pytest.raises(TokenStorageError, match=match):
        store(path).load_tokens()


# ---------------------------------------------------------------------------
# Atomic, private writes
# ---------------------------------------------------------------------------


def test_file_is_private(path: Path) -> None:
    old_umask = os.umask(0)
    try:
        store(path).save_tokens("a", "r", utc_now())
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_no_temp_files_left_behind(path: Path) -> None:
    p = store(path)
    for i in range(3):
        p.save_tokens(f"a{i}", f"r{i}", utc_now())
    assert sorted(f.name for f in path.parent.iterdir()) == ["tokens.json"]


def test_predictable_tmp_symlink_is_not_followed(path: Path, tmp_path: Path) -> None:
    """The old implementation wrote to ``tokens.json.tmp`` with O_TRUNC."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "tokens.json.tmp").symlink_to(victim)
    store(path).save_tokens("a", "r", utc_now())
    assert victim.read_text() == "keep me"


def test_symlink_at_target_is_replaced_not_followed(path: Path, tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    path.symlink_to(victim)
    store(path).save_tokens("a", "r", utc_now())
    assert victim.read_text() == "keep me"
    assert not path.is_symlink()


def test_failed_replace_cleans_up(path: Path, monkeypatch) -> None:
    def boom(src: str, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("comdirect_client.token_storage.os.replace", boom)
    with pytest.raises(TokenStorageError, match="disk full"):
        store(path).save_tokens("a", "r", utc_now())
    assert list(path.parent.iterdir()) == []


def test_failed_write_keeps_previous_file(path: Path, monkeypatch) -> None:
    p = store(path)
    p.save_tokens("old-a", "old-r", utc_now())

    def boom(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr("comdirect_client.token_storage.os.fsync", boom)
    with pytest.raises(TokenStorageError):
        p.save_tokens("new-a", "new-r", utc_now())
    monkeypatch.undo()
    loaded = store(path).load_tokens()
    assert loaded is not None and loaded[0] == "old-a"
    assert sorted(f.name for f in path.parent.iterdir()) == ["tokens.json"]


def fail_directory_fsync(monkeypatch, code: int) -> list[int]:
    """Make ``os.fsync`` of directory descriptors fail with ``code``; file
    fsyncs work. Returns the list of injected failures."""
    real_fsync = os.fsync
    injected: list[int] = []

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            injected.append(code)
            raise OSError(code, os.strerror(code))
        real_fsync(fd)

    monkeypatch.setattr("comdirect_client.token_storage.os.fsync", fsync)
    return injected


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOSPC, errno.EROFS, errno.EDQUOT])
def test_directory_fsync_io_error_fails_the_save(path: Path, monkeypatch, code: int) -> None:
    """The rename may not survive a crash: the save must not report success."""
    p = store(path)
    p.save_tokens("old-a", "old-r", utc_now())
    injected = fail_directory_fsync(monkeypatch, code)
    with pytest.raises(TokenStorageError, match="Failed to save tokens"):
        p.save_tokens("new-a", "new-r", utc_now(), refresh_outcome_unknown=True)
    assert injected == [code]
    assert p.last_refresh_outcome_unknown is False  # not recorded as saved
    assert sorted(f.name for f in path.parent.iterdir()) == ["tokens.json"]  # no temp left


@pytest.mark.parametrize(
    "code", sorted({errno.EINVAL, errno.EBADF, errno.ENOTSUP, errno.EOPNOTSUPP})
)
def test_directory_fsync_not_supported_is_skipped(path: Path, monkeypatch, code: int) -> None:
    injected = fail_directory_fsync(monkeypatch, code)
    p = store(path)
    p.save_tokens("a", "r", utc_now(), refresh_outcome_unknown=True)
    assert injected == [code]
    assert p.last_refresh_outcome_unknown is True
    loaded = store(path).load_tokens()
    assert loaded is not None and loaded[0] == "a"


@pytest.mark.parametrize(
    ("code", "fails"), [(errno.EIO, True), (errno.EACCES, True), (errno.EINVAL, False)]
)
def test_directory_open_error_for_fsync(path: Path, monkeypatch, code: int, fails: bool) -> None:
    real_open = os.open

    def open_(target, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if flags & os.O_DIRECTORY:
            raise OSError(code, os.strerror(code))
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr("comdirect_client.token_storage.os.open", open_)
    if fails:
        with pytest.raises(TokenStorageError):
            store(path).save_tokens("a", "r", utc_now())
    else:
        store(path).save_tokens("a", "r", utc_now())


# ---------------------------------------------------------------------------
# Safe reads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_too_open_permissions_are_not_loaded(path: Path, mode: int, caplog) -> None:
    store(path).save_tokens("a", "r", utc_now())
    os.chmod(path, mode)
    assert store(path).load_tokens() is None
    assert "too open" in caplog.text
    # Not silently "fixed" either.
    assert stat.S_IMODE(path.stat().st_mode) == mode


def test_foreign_owner_is_not_loaded(path: Path, monkeypatch, caplog) -> None:
    store(path).save_tokens("a", "r", utc_now())
    real_uid = os.getuid()
    monkeypatch.setattr("comdirect_client.token_storage.os.getuid", lambda: real_uid + 1)
    assert store(path).load_tokens() is None
    assert "another user" in caplog.text


def test_symlinked_token_file_is_not_loaded(path: Path, tmp_path: Path, caplog) -> None:
    real = tmp_path / "real.json"
    store(real).save_tokens("a", "r", utc_now())
    path.symlink_to(real)
    assert store(path).load_tokens() is None
    assert "symlink" in caplog.text


def test_directory_at_path_is_not_loaded(path: Path, caplog) -> None:
    path.mkdir(mode=0o700)
    assert store(path).load_tokens() is None
    assert "not a regular file" in caplog.text


def test_unreadable_file(path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip("root can read anything")
    store(path).save_tokens("a", "r", utc_now())
    os.chmod(path, 0o000)
    try:
        with pytest.raises(TokenStorageError, match="Failed to read"):
            store(path).load_tokens()
    finally:
        os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def test_relative_path_is_resolved_once(tmp_path: Path, monkeypatch) -> None:
    """A later chdir must not redirect reads/writes/deletes to another directory."""
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    p = TokenPersistence("tokens.json", binding=BINDING)
    p.acquire_lock()
    try:
        assert p.storage_path is not None and p.storage_path.is_absolute()
        monkeypatch.chdir(elsewhere)
        p.save_tokens("a", "r", utc_now() + timedelta(minutes=5))
        assert (home / "tokens.json").exists()
        assert not (elsewhere / "tokens.json").exists()
        assert p.load_tokens() is not None
        p.clear_tokens()
        assert not (home / "tokens.json").exists()
    finally:
        p.release_lock()


def test_symlinked_parent_directory_is_resolved(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    p = TokenPersistence(str(tmp_path / "link" / "tokens.json"), binding=BINDING)
    assert p.storage_path == real.resolve() / "tokens.json"


def test_fifo_at_token_path_does_not_block(path: Path, caplog) -> None:
    os.mkfifo(path, 0o600)
    result: list[object] = []
    worker = threading.Thread(target=lambda: result.append(store(path).load_tokens()), daemon=True)
    worker.start()
    worker.join(2)
    if worker.is_alive():  # unblock the reader so the thread can finish
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        worker.join(2)
        pytest.fail("load_tokens() blocked on a FIFO")
    assert result == [None]
    assert "not a regular file" in caplog.text


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_lock_path_must_be_a_regular_file(path: Path, kind: str) -> None:
    lock = path.with_name(path.name + ".lock")
    if kind == "fifo":
        os.mkfifo(lock, 0o600)
    else:
        lock.mkdir()
    with pytest.raises(TokenStorageError):
        store(path).acquire_lock()


def test_clear_failure_is_raised(path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip("root ignores directory permissions")
    p = store(path)
    p.save_tokens("a", "r", utc_now())
    os.chmod(path.parent, 0o500)
    try:
        with pytest.raises(TokenStorageError, match="delete"):
            p.clear_tokens()
    finally:
        os.chmod(path.parent, 0o700)
    assert path.exists()


def test_lock_is_exclusive(path: Path) -> None:
    first, second = store(path), store(path)
    first.acquire_lock()
    first.acquire_lock()  # re-entrant for the same instance
    with pytest.raises(TokenStorageLockedError):
        second.acquire_lock()
    first.release_lock()
    second.acquire_lock()
    second.release_lock()
    second.release_lock()  # idempotent


# ---------------------------------------------------------------------------
# Refresh state (unknown outcome, retry block)
# ---------------------------------------------------------------------------


def test_refresh_state_roundtrip(path: Path) -> None:
    not_before = utc_now() + timedelta(seconds=100)
    store(path).save_tokens(
        "a",
        "r",
        utc_now(),
        refresh_outcome_unknown=True,
        refresh_not_before=not_before,
    )
    data = json.loads(path.read_text())
    assert data["refresh_outcome_unknown"] is True
    assert data["refresh_not_before"] == not_before.isoformat()
    loaded = store(path)
    assert loaded.load_tokens() is not None
    assert loaded.last_refresh_outcome_unknown is True
    assert loaded.last_refresh_not_before == not_before


def test_v2_file_without_refresh_state_loads_with_defaults(path: Path) -> None:
    write_raw(
        path,
        {
            "format": FILE_FORMAT,
            "version": 2,
            "binding": BINDING,
            "access_token": "a",
            "refresh_token": "r",
            "token_expiry": utc_now().isoformat(),
            "token_lifetime": 599,
        },
    )
    loaded = store(path)
    assert loaded.load_tokens() is not None
    assert loaded.last_refresh_outcome_unknown is False
    assert loaded.last_refresh_not_before is None


@pytest.mark.parametrize(
    ("unknown", "not_before", "expect_unknown"),
    [("yes", "garbage", True), (1, 12, True), (None, None, True), (0, None, True)],
)
def test_malformed_refresh_state_loads_conservatively(
    path: Path, unknown: object, not_before: object, expect_unknown: bool
) -> None:
    write_raw(
        path,
        {
            "format": FILE_FORMAT,
            "version": 2,
            "binding": BINDING,
            "access_token": "a",
            "refresh_token": "r",
            "token_expiry": utc_now().isoformat(),
            "refresh_outcome_unknown": unknown,
            "refresh_not_before": not_before,
        },
    )
    loaded = store(path)
    assert loaded.load_tokens() is not None
    assert loaded.last_refresh_outcome_unknown is expect_unknown
    assert loaded.last_refresh_not_before is None


def _v2(**fields: object) -> dict:
    data: dict = {
        "format": FILE_FORMAT,
        "version": 2,
        "binding": BINDING,
        "access_token": "a",
        "refresh_token": "r",
        "token_expiry": utc_now().isoformat(),
    }
    data.update(fields)
    return data


@pytest.mark.parametrize(
    "expiry",
    ["0001-01-01T00:00:00", "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"],
)
def test_token_expiry_outside_a_sane_range_is_rejected(path: Path, expiry: str) -> None:
    write_raw(path, _v2(token_expiry=expiry))
    with pytest.raises(TokenStorageError, match="out of range"):
        store(path).load_tokens()


def test_token_expiry_is_normalized_to_utc(path: Path) -> None:
    write_raw(path, _v2(token_expiry="2030-01-01T01:00:00+01:00"))
    loaded = store(path).load_tokens()
    assert loaded is not None
    assert loaded[2] == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert loaded[2].utcoffset() == timedelta(0)


@pytest.mark.parametrize("lifetime", [10**400, 86401, 0, -5, 1.5, True])
def test_token_lifetime_outside_http_bounds_is_dropped(path: Path, lifetime: object) -> None:
    write_raw(path, _v2(token_lifetime=lifetime))
    loaded = store(path)
    assert loaded.load_tokens() is not None
    assert loaded.last_token_lifetime is None


def test_extreme_refresh_not_before_loads_without_error(path: Path) -> None:
    write_raw(path, _v2(refresh_not_before="9999-12-31T23:59:59-01:00"))
    loaded = store(path)
    assert loaded.load_tokens() is not None
