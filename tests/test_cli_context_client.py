"""``cw.cli._context_client``: the client a worktree command runs for (#4601)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click
import pytest

from cw.cli._context_client import resolve_context_client
from tests._clients_yaml import ClientSpec, write_clients_yaml

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _clients(tmp_path: Path) -> None:
    write_clients_yaml(
        ClientSpec("client-a", tmp_path / "ws-a"),
        ClientSpec("client-b", tmp_path / "ws-b"),
        ensure_workspaces=True,
    )


def test_the_option_wins_over_the_context_client() -> None:
    assert resolve_context_client("client-b", {"client": "client-a"}).name == "client-b"


def test_the_context_client_is_the_fallback() -> None:
    assert resolve_context_client(None, {"client": "client-b"}).name == "client-b"


@pytest.mark.parametrize("context", [None, {}, {"client": ""}, {"client": 3}])
def test_no_client_is_a_usage_error(context: dict[str, object] | None) -> None:
    with pytest.raises(click.UsageError, match="no client: pass -c/--client"):
        resolve_context_client(None, context)


def test_an_unknown_client_is_a_usage_error() -> None:
    with pytest.raises(click.UsageError, match="nope"):
        resolve_context_client("nope", None)
