"""Token persistence through ComdirectClient: restart, rotation, binding, lock."""

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import CLIENT_ID, CLIENT_SECRET, PASSWORD, USERNAME, FakeComdirect, login

from comdirect_client import TokenStorageError, TokenStorageLockedError
from comdirect_client import client as client_module
from comdirect_client.client import ComdirectClient


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "tokens.json"


async def test_two_clients_cannot_share_a_token_file(make_client, path: Path) -> None:
    first = make_client(token_storage_path=str(path))
    with pytest.raises(TokenStorageLockedError):
        make_client(token_storage_path=str(path))
    await first.close()
    make_client(token_storage_path=str(path))


async def test_locked_token_file_does_not_leak_an_http_client(
    make_client, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make_client(token_storage_path=str(path))
    created: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient

    def tracking(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        created.append(real(*args, **kwargs))
        return created[-1]

    monkeypatch.setattr(client_module.httpx, "AsyncClient", tracking)
    with pytest.raises(TokenStorageLockedError):
        ComdirectClient(CLIENT_ID, CLIENT_SECRET, USERNAME, PASSWORD, token_storage_path=str(path))
    for http in created:  # pragma: no cover - only on regression
        await http.aclose()
    assert created == []  # no unclosed client was created
    await first.close()


async def test_failed_construction_releases_the_token_file_lock(
    make_client, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        raise RuntimeError("no HTTP client")

    with monkeypatch.context() as patch:
        patch.setattr(client_module.httpx, "AsyncClient", broken)
        with pytest.raises(RuntimeError, match="no HTTP client"):
            ComdirectClient(
                CLIENT_ID, CLIENT_SECRET, USERNAME, PASSWORD, token_storage_path=str(path)
            )
    make_client(token_storage_path=str(path))  # the lock was released


async def test_own_http_client_is_untouched_when_the_token_file_is_locked(
    make_client, path: Path
) -> None:
    first = make_client(token_storage_path=str(path))
    async with httpx.AsyncClient() as own:
        with pytest.raises(TokenStorageLockedError):
            ComdirectClient(
                CLIENT_ID,
                CLIENT_SECRET,
                USERNAME,
                PASSWORD,
                token_storage_path=str(path),
                http_client=own,
            )
        assert not own.is_closed
    await first.close()


# ---------------------------------------------------------------------------
# Client integration: restart / restore / rotation
# ---------------------------------------------------------------------------


async def test_restart_restores_tokens_without_new_login(
    fake: FakeComdirect, make_client, path: Path
) -> None:
    first = make_client(token_storage_path=str(path))
    await login(first)
    await first.close()

    second = make_client(token_storage_path=str(path))
    assert second.is_authenticated()
    balances = await second.get_account_balances()
    assert len(balances) == 1
    assert fake.count("POST", "/oauth/token", grant="password") == 1


async def test_refresh_rotation_is_persisted(fake: FakeComdirect, make_client, path: Path) -> None:
    client = make_client(token_storage_path=str(path))
    await login(client)
    assert await client.refresh_token()
    stored = json.loads(path.read_text())
    assert stored["refresh_token"] == client._refresh_token
    assert stored["refresh_token"] in fake.refresh_tokens


async def test_restored_tokens_with_other_username_are_ignored(
    fake: FakeComdirect, make_client, path: Path
) -> None:
    first = make_client(token_storage_path=str(path))
    await login(first)
    await first.close()
    other = make_client(token_storage_path=str(path), username="87654321")
    assert not other.is_authenticated()


async def test_rejected_refresh_clears_file(fake: FakeComdirect, make_client, path: Path) -> None:
    client = make_client(token_storage_path=str(path))
    await login(client)
    fake.refresh_tokens.clear()
    assert await client.refresh_token() is False
    assert not path.exists()


async def test_corrupt_file_does_not_crash_client(make_client, path: Path, caplog) -> None:
    path.write_text("{ broken")
    os.chmod(path, 0o600)
    client = make_client(token_storage_path=str(path))
    assert not client.is_authenticated()
    assert "Failed to restore tokens" in caplog.text


async def test_save_failure_is_logged_not_raised(
    fake: FakeComdirect, make_client, path: Path, monkeypatch, caplog
) -> None:
    client = make_client(token_storage_path=str(path))

    def boom(*args: object, **kwargs: object) -> None:
        raise TokenStorageError("disk full")

    monkeypatch.setattr(client._token_storage, "save_tokens", boom)
    await login(client)
    assert "Failed to save tokens" in caplog.text


@pytest.mark.parametrize(
    "fields",
    [{"token_expiry": "0001-01-01T00:00:00"}, {"token_lifetime": 10**400}],
)
async def test_extreme_values_in_the_token_file_do_not_break_the_client(
    fake: FakeComdirect, make_client, path: Path, fields: dict
) -> None:
    first = make_client(token_storage_path=str(path))
    await login(first)
    await first.close()
    data = json.loads(path.read_text())
    data.update(fields)
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)
    client = make_client(token_storage_path=str(path))
    async with client:
        if client.is_authenticated():
            await client.get_account_balances()
        else:
            await login(client)
