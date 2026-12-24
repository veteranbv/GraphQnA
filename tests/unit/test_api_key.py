import ast
from pathlib import Path

import pytest

from graphqna.api.auth import is_valid_key, require_configured_key

ROOT = Path(__file__).resolve().parents[2]
TREE = ast.parse((ROOT / "graphqna/api/server.py").read_text())


@pytest.mark.parametrize("configured", [None, "", "  "])
def test_without_a_key_the_api_does_not_start(configured):
    """It used to start and answer every request that had any key."""
    with pytest.raises(RuntimeError, match="GRAPHQNA_API_KEY is not set"):
        require_configured_key(configured)


def test_with_a_key_the_api_starts():
    require_configured_key("a-key")


@pytest.mark.parametrize(
    "given, configured, valid",
    [
        ("Key-1", "Key-1", True),
        ("KEY-1", "key-1", True),
        ("key-1", "key-1\n", True),
        ("key-2", "key-1", False),
        ("key", "key-1", False),
        ("kéy", "key-1", False),
        ("", "key-1", False),
        ("anything", None, False),
        ("", "", False),
        (" ", " ", False),
    ],
)
def test_only_the_configured_key_is_valid(given, configured, valid):
    assert is_valid_key(given, configured) is valid


def _function(name):
    return next(
        ast.unparse(node)
        for node in ast.walk(TREE)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


@pytest.mark.parametrize("name", ["lifespan", "start"])
def test_every_way_to_start_checks_the_key_first(name):
    """uvicorn with reload keeps running when the application itself cannot start."""
    body = _function(name)
    check = body.index("require_configured_key(get_settings().api_key)")
    assert check < body.index("yield" if name == "lifespan" else "uvicorn.run(")


def test_the_key_of_a_request_is_checked_and_not_logged():
    body = _function("verify_api_key")
    assert "if not is_valid_key(api_key, settings.api_key):" in body
    assert "{api_key" not in body and "api_key[" not in body
