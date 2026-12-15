"""Tests for cw.codex_impl._argv: the write-capable IMPL turn argv (#3061)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.codex_impl._argv import (
    ImplArgvPolicyError,
    build_impl_argv,
    require_impl_approval_argv,
)
from cw.codex_review import _exec_policy_argv

if TYPE_CHECKING:
    from pathlib import Path


def _argv(
    tmp_path: Path,
    *,
    model: str | None = "gpt-x",
    reasoning_effort: str | None = "high",
    other_servers: tuple[str, ...] = (),
) -> list[str]:
    return build_impl_argv(
        schema_path=tmp_path / "schema.json",
        output_path=tmp_path / "out.json",
        model=model,
        reasoning_effort=reasoning_effort,
        other_servers=other_servers,
    )


def test_default_impl_argv_literal(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert argv == [
        "codex",
        "exec",
        *_exec_policy_argv(),
        "--json",
        "--ephemeral",
        "-c",
        "model_reasoning_effort=high",
        "--output-schema",
        str(tmp_path / "schema.json"),
        "-o",
        str(tmp_path / "out.json"),
        "-m",
        "gpt-x",
    ]
    assert "--sandbox" not in argv


def test_model_is_omitted_when_none_and_effort_when_none(tmp_path: Path) -> None:
    argv = _argv(tmp_path, model=None, reasoning_effort=None)
    assert "-m" not in argv
    assert not any(a.startswith("model_reasoning_effort") for a in argv)
    assert argv[-2:] == ["-o", str(tmp_path / "out.json")]


def test_built_argv_passes_the_approval_check(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert argv[2:4] == _exec_policy_argv()
    assert argv.count("approval_policy=never") == 1
    require_impl_approval_argv(argv)


def test_require_impl_approval_argv_refuses_a_missing_or_duplicated_policy(
    tmp_path: Path,
) -> None:
    doubled = [*_argv(tmp_path), *_exec_policy_argv()]
    with pytest.raises(ImplArgvPolicyError):
        require_impl_approval_argv(doubled)
    missing = ["codex", "exec", "--json"]
    with pytest.raises(ImplArgvPolicyError):
        require_impl_approval_argv(missing)


def test_other_mcp_servers_are_disabled(tmp_path: Path) -> None:
    argv = _argv(tmp_path, other_servers=("linear", "notion"))
    assert "mcp_servers.linear.enabled=false" in argv
    assert "mcp_servers.notion.enabled=false" in argv
    assert not any("enabled_tools" in a or a.endswith(".enabled=true") for a in argv)
