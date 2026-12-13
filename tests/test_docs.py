"""Keep README code and the example script in sync with the library."""

import ast
import importlib.util
import inspect
import json
import os
import re
import stat
import textwrap
from pathlib import Path

import httpx
import pytest
from conftest import ACCOUNT_ID, FakeComdirect, transaction

from comdirect_client import ComdirectClient

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
PY_BLOCKS = re.findall(r"```python\n(.*?)```", README, flags=re.S)


def test_readme_has_python_blocks() -> None:
    assert len(PY_BLOCKS) >= 8


@pytest.mark.parametrize("index", range(len(PY_BLOCKS)))
def test_readme_block_compiles_and_uses_existing_methods(index: int) -> None:
    source = textwrap.dedent(PY_BLOCKS[index])
    tree = compile(
        source,
        f"README-block-{index}",
        "exec",
        flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "client"
        ):
            assert hasattr(ComdirectClient, node.attr), f"README uses unknown client.{node.attr}"


def test_readme_constructor_signature_matches_code() -> None:
    block = README.split("<!-- signature:ComdirectClient -->", 1)[1]
    block = block.split("```text\n", 1)[1].split("```", 1)[0]
    documented = []
    for line in block.splitlines()[1:]:
        line = line.strip().rstrip(",")
        if line in ("", ")"):
            continue
        documented.append("*" if line == "*" else line.split(":")[0].strip())
    actual = []
    for p in list(inspect.signature(ComdirectClient.__init__).parameters.values())[1:]:
        if p.kind == p.KEYWORD_ONLY and "*" not in actual:
            actual.append("*")
        actual.append(p.name)
    assert documented == actual


def test_readme_mentions_every_public_method() -> None:
    public = [
        name
        for name, member in inspect.getmembers(ComdirectClient)
        if not name.startswith("_") and callable(member)
    ]
    missing = [name for name in public if f"{name}(" not in README]
    assert missing == []


# ---------------------------------------------------------------------------
# Example script, run against the fake API
# ---------------------------------------------------------------------------


def load_example():
    spec = importlib.util.spec_from_file_location(
        "basic_usage_example", ROOT / "examples" / "basic_usage.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_example_runs_against_fake_api(
    fake: FakeComdirect, monkeypatch, tmp_path, caplog
) -> None:
    caplog.set_level("INFO")
    fake.transactions = [transaction(f"R{i:05d}") for i in range(620)]
    for key, value in {
        "COMDIRECT_CLIENT_ID": "test-client-id",
        "COMDIRECT_CLIENT_SECRET": "test-client-secret-XYZ",
        "COMDIRECT_USERNAME": "12345678",
        "COMDIRECT_PASSWORD": "secret-password-123",
        "HOME": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(fake.handler), **kw),
    )
    monkeypatch.setattr("comdirect_client.auth_flow._sleep", _no_sleep)
    example = load_example()
    export = tmp_path / "out.json"

    assert await example.main(export) == 0

    rows = json.loads(export.read_text())
    assert len(rows) == 620
    assert stat.S_IMODE(os.stat(export).st_mode) == 0o600
    assert ACCOUNT_ID not in caplog.text
    assert (tmp_path / ".config" / "comdirect-client" / "tokens.json").exists()
    # Second run reuses the stored tokens (no new password grant) and refuses
    # to overwrite an existing export.
    with pytest.raises(FileExistsError):
        await example.main(export)
    assert fake.count("POST", "/oauth/token", grant="password") == 1


async def test_example_without_credentials(monkeypatch) -> None:
    for key in ["COMDIRECT_CLIENT_ID", "COMDIRECT_CLIENT_SECRET", "COMDIRECT_USERNAME"]:
        monkeypatch.delenv(key, raising=False)
    example = load_example()
    assert await example.main(None) == 2


async def _no_sleep(delay: float) -> None:
    return None
