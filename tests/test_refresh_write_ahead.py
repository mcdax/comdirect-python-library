"""Persisted refresh state: write-ahead before every refresh, stale reauth
jobs from the token file and the capped retry block."""

import asyncio
import errno
import json
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import FakeComdirect, json_response, login, settle_callbacks
from test_lifecycle import expire_now, refreshes

from comdirect_client import RefreshOutcomeUnknownError, TokenStorageError


def password_grants(fake: FakeComdirect) -> int:
    return fake.count("POST", "/oauth/token", grant="password")


def file_state(path: Path) -> dict:
    return json.loads(path.read_text())


async def leave_unknown_outcome(fake: FakeComdirect, make_client, path: Path) -> None:
    """A first client ends with a persisted unknown refresh outcome."""
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", httpx.ReadTimeout("t"))  # raised before the fake processes it
    expire_now(client)
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    await client.close()
    assert file_state(path)["refresh_outcome_unknown"] is True


def fail_saves(client) -> None:
    def broken(*args, **kwargs) -> None:
        raise TokenStorageError("disk full")

    client._token_storage.save_tokens = broken


# ---------------------------------------------------------------------------
# Write-ahead: the file says "unknown" before the refresh token is sent
# ---------------------------------------------------------------------------


async def test_refresh_is_marked_unknown_on_disk_before_it_is_sent(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    seen: list[bool] = []
    fake.push("refresh", lambda request: seen.append(file_state(path)["refresh_outcome_unknown"]))
    assert await client.refresh_token() is True
    assert seen == [True]
    state = file_state(path)
    assert state["refresh_outcome_unknown"] is False
    assert state["refresh_token"] == client._refresh_token


async def test_failed_write_ahead_sends_nothing(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    fail_saves(client)
    with pytest.raises(TokenStorageError):
        await client.refresh_token()
    with pytest.raises(TokenStorageError, match="paused"):  # retry block, still nothing sent
        await client.refresh_token()
    assert refreshes(fake) == 0
    assert client._unknown_generation is None  # nothing was sent
    assert client.is_authenticated()


@pytest.mark.parametrize("code", [errno.EIO, errno.EINVAL])
async def test_directory_fsync_error_during_write_ahead(
    fake: FakeComdirect, make_client, tmp_path: Path, monkeypatch, code: int
) -> None:
    """EIO: the write-ahead mark may not be durable, so nothing is sent.
    EINVAL (directory fsync not supported): the refresh goes ahead."""
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(code, os.strerror(code))
        real_fsync(fd)

    monkeypatch.setattr("comdirect_client.token_storage.os.fsync", fsync)
    if code == errno.EIO:
        with pytest.raises(TokenStorageError, match="Failed to save tokens"):
            await client.refresh_token()
        assert refreshes(fake) == 0
        assert client._unknown_generation is None  # nothing was sent
    else:
        assert await client.refresh_token() is True
        assert refreshes(fake) == 1
        assert file_state(path)["refresh_token"] == client._refresh_token


async def test_failed_write_ahead_blocks_the_background_loop(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    client = make_client(token_storage_path=str(tmp_path / "tokens.json"))
    await login(client)
    await client._stop_refresh_task()
    fail_saves(client)
    calls = 0
    original = client._do_refresh

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await original(*args, **kwargs)

    client._do_refresh = counting
    expire_now(client)
    async with client:
        await asyncio.sleep(0.2)
    assert refreshes(fake) == 0
    assert 1 <= calls <= 20, calls  # retry block, no hot loop


async def test_save_error_after_a_timeout_still_protects_the_successor(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()

    def timeout_after_disk_broke(request: httpx.Request) -> httpx.Response:
        fail_saves(client)
        raise httpx.ReadTimeout("t", request=request)

    fake.push("refresh", timeout_after_disk_broke)
    expire_now(client)
    with pytest.raises(RefreshOutcomeUnknownError):
        await client.get_account_balances()
    await client.close()

    successor = make_client(token_storage_path=str(path))
    async with successor:
        expire_now(successor)
        with pytest.raises(RefreshOutcomeUnknownError):
            await successor.get_account_balances()
    assert refreshes(fake) == 1


async def test_crash_during_a_refresh_is_an_unknown_outcome_for_the_successor(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    fake.refresh_gate = asyncio.Event()  # never answered: the process "dies"
    refresh = asyncio.ensure_future(client.refresh_token())
    await asyncio.sleep(0.01)
    client._token_storage.release_lock()  # what the kernel does on process death

    reasons: list[str] = []
    successor = make_client(token_storage_path=str(path), reauth_callback=reasons.append)
    async with successor:
        await asyncio.sleep(0.05)
        expire_now(successor)
        with pytest.raises(RefreshOutcomeUnknownError):
            await successor.get_account_balances()
        await settle_callbacks(successor)
    assert reasons == ["refresh_outcome_unknown"]
    assert refreshes(fake) == 1
    fake.refresh_gate.set()  # let the "dead" client's task end for the teardown
    await refresh


async def test_refresh_not_sent_clears_the_write_ahead_mark(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    fake.push("refresh", *[httpx.ConnectError("down")] * 3)
    assert await client.refresh_token() is False
    state = file_state(path)
    assert state["refresh_outcome_unknown"] is False
    assert state["refresh_not_before"] is not None
    assert client._unknown_generation is None


async def test_unsent_resend_keeps_an_earlier_unknown_outcome(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    await leave_unknown_outcome(fake, make_client, path)
    successor = make_client(token_storage_path=str(path))
    fake.push("refresh", *[httpx.ConnectError("down")] * 3)
    assert await successor.refresh_token() is False  # explicit resend, never sent
    assert file_state(path)["refresh_outcome_unknown"] is True
    assert successor._unknown_generation == successor._token_generation


async def test_rejected_refresh_with_undeletable_file_stays_unknown_on_disk(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()

    def broken_clear() -> None:
        raise TokenStorageError("read-only")

    client._token_storage.clear_tokens = broken_clear
    fake.push("refresh", json_response(400, {"error": "invalid_grant"}))
    assert await client.refresh_token() is False
    assert not client.is_authenticated()
    assert file_state(path)["refresh_outcome_unknown"] is True  # never resent from disk


# ---------------------------------------------------------------------------
# A reauth job loaded from the file belongs to that token generation
# ---------------------------------------------------------------------------


async def test_loaded_unknown_outcome_does_not_reauth_after_logout(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    await leave_unknown_outcome(fake, make_client, path)
    reasons: list[str] = []

    async def reauth(reason: str) -> None:
        reasons.append(reason)
        await successor.authenticate()

    successor = make_client(token_storage_path=str(path), reauth_callback=reauth)
    await successor.logout()
    async with successor:
        await asyncio.sleep(0.05)
        await settle_callbacks(successor)
    assert reasons == []
    assert not successor.is_authenticated()
    assert password_grants(fake) == 1


@pytest.mark.parametrize("action", ["refresh", "login"])
async def test_loaded_unknown_outcome_does_not_reauth_after_new_tokens(
    fake: FakeComdirect, make_client, tmp_path: Path, action: str
) -> None:
    path = tmp_path / "tokens.json"
    await leave_unknown_outcome(fake, make_client, path)
    reasons: list[str] = []
    successor = make_client(token_storage_path=str(path), reauth_callback=reasons.append)
    if action == "refresh":
        assert await successor.refresh_token() is True
    else:
        await successor.authenticate()
    async with successor:
        await asyncio.sleep(0.05)
        await settle_callbacks(successor)
    assert reasons == []


# ---------------------------------------------------------------------------
# The 24 h cap of a loaded retry block is written back
# ---------------------------------------------------------------------------


async def test_far_future_retry_block_is_capped_once_and_written_back(
    fake: FakeComdirect, make_client, tmp_path: Path
) -> None:
    path = tmp_path / "tokens.json"
    client = make_client(token_storage_path=str(path))
    await login(client)
    await client._stop_refresh_task()
    far = datetime.now(timezone.utc) + timedelta(days=30)
    client._token_storage.save_tokens(
        client._access_token,
        client._refresh_token,
        client._token_expiry,
        token_lifetime=599,
        refresh_not_before=far,
    )
    await client.close()

    successor = make_client(token_storage_path=str(path))
    stored = datetime.fromisoformat(file_state(path)["refresh_not_before"])
    assert stored <= datetime.now(timezone.utc) + timedelta(seconds=86400 + 5)
    remaining = successor._refresh_not_before - time.monotonic()
    assert 86400 - 60 < remaining <= 86400 + 5
