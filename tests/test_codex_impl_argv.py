"""Tests for cw.codex_impl._argv: the write-capable IMPL turn argv (#3061)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.codex_impl._argv import (
    ImplArgvPolicyError,
    build_impl_argv,
    require_impl_approval_argv,
)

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
    assert not any(a.startswith("approval_policy=") for a in argv)
    require_impl_approval_argv(argv)


@pytest.mark.parametrize(
    "override",
    [
        ["-c", "approval_policy=never"],
        ["--config=approvals_reviewer=auto_review"],
        ["--ask-for-approval", "never"],
        ["--sandbox=read-only"],
        ["-c", "sandbox_mode = 'workspace-write'"],
    ],
)
def test_reject_host_override(tmp_path: Path, override: list[str]) -> None:
    with pytest.raises(ImplArgvPolicyError):
        require_impl_approval_argv([*_argv(tmp_path), *override])


def test_other_mcp_servers_are_disabled(tmp_path: Path) -> None:
    argv = _argv(tmp_path, other_servers=("linear", "notion"))
    assert "mcp_servers.linear.enabled=false" in argv
    assert "mcp_servers.notion.enabled=false" in argv
    assert not any("enabled_tools" in a or a.endswith(".enabled=true") for a in argv)
