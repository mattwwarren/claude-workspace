"""Fixtures for ``cw ticket snapshot`` and the submissions it leaves (#4599).

One client ``acme`` whose workspace names its tracker, and a worktree the test
runs in. Shared by ``test_cli_ticket.py`` and ``test_ticket_submission.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.cli_preflight import _write_tracker_config
from tests._ticket_view_helpers import ACME, install_acme_client

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models.bindings import Bindings


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty worktree, and the current directory of the test."""
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.chdir(wt)
    return wt


@pytest.fixture
def github_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The ``acme`` client on ``github-issues``; returns its workspace."""
    install_acme_client(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    _write_tracker_config(ws, "github-issues")
    return ws


@pytest.fixture
def linear_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The ``acme`` client on ``linear``; returns its workspace."""
    install_acme_client(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    _write_tracker_config(ws, "linear")
    return ws


def bind_operators(workspace: Path, bindings: Bindings) -> None:
    """Rewrite ``acme`` with *bindings* (its ``tickets.operator_ids``)."""
    write_clients_yaml(
        ClientSpec(
            ACME,
            workspace,
            extra={"bindings": bindings.model_dump(mode="json", exclude_unset=True)},
        )
    )
