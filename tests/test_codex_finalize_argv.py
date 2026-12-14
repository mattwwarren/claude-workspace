"""Tests for cw.codex_finalize._argv: the FINALIZE turn argv (#3062, #4253)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.codex_finalize._argv import (
    FinalizeArgvPolicyError,
    build_finalize_argv,
    require_finalize_approval_argv,
)
from cw.codex_review import _exec_policy_argv
from cw.tracker_io import TrackerIoConfigError

if TYPE_CHECKING:
    from pathlib import Path


def _argv(
    tmp_path: Path,
    *,
    model: str | None = "gpt-x",
    reasoning_effort: str | None = "high",
    other_servers: tuple[str, ...] = (),
) -> list[str]:
    return build_finalize_argv(
        schema_path=tmp_path / "schema.json",
        output_path=tmp_path / "out.json",
        model=model,
        reasoning_effort=reasoning_effort,
        other_servers=other_servers,
    )


def test_default_finalize_argv_literal(tmp_path: Path) -> None:
    assert _argv(tmp_path, other_servers=("linear",)) == [
        "codex",
        "exec",
        "-c",
        "approval_policy=never",
        "--json",
        "--ephemeral",
        "-c",
        "model_reasoning_effort=high",
        "-c",
        "mcp_servers.linear.enabled=false",
        "--output-schema",
        str(tmp_path / "schema.json"),
        "-o",
        str(tmp_path / "out.json"),
        "-m",
        "gpt-x",
    ]


def test_output_schema_and_output_file_flags_carry_the_paths(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert argv[argv.index("--output-schema") + 1] == str(tmp_path / "schema.json")
    assert argv[argv.index("-o") + 1] == str(tmp_path / "out.json")


def test_model_and_effort_are_omitted_when_none(tmp_path: Path) -> None:
    argv = _argv(tmp_path, model=None, reasoning_effort=None)
    assert "-m" not in argv
    assert not any(a.startswith("model_reasoning_effort") for a in argv)
    assert argv[-2:] == ["-o", str(tmp_path / "out.json")]


def test_the_turn_carries_no_sandbox_flag(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert "--sandbox" not in argv
    assert argv[2:4] == _exec_policy_argv()
    assert argv.count("approval_policy=never") == 1


def test_every_declared_mcp_server_is_disabled(tmp_path: Path) -> None:
    argv = _argv(tmp_path, other_servers=("linear", "notion", "github"))
    for name in ("linear", "notion", "github"):
        assert f"mcp_servers.{name}.enabled=false" in argv
    assert not any("enabled_tools" in a or a.endswith(".enabled=true") for a in argv)


def test_an_unaddressable_server_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TrackerIoConfigError):
        _argv(tmp_path, other_servers=("bad.name",))


def test_the_built_argv_satisfies_the_policy_check(tmp_path: Path) -> None:
    require_finalize_approval_argv(_argv(tmp_path, other_servers=("linear",)))


def test_a_missing_approval_override_is_refused(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    missing = [*argv[:2], *argv[4:]]
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv(missing)


def test_a_duplicated_approval_override_is_refused(tmp_path: Path) -> None:
    doubled = [*_argv(tmp_path), *_exec_policy_argv()]
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv(doubled)


def test_a_policy_that_does_not_follow_codex_exec_is_refused(tmp_path: Path) -> None:
    shifted = ["codex", "exec", "--json", *_argv(tmp_path)[2:]]
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv(shifted)


def test_an_empty_argv_is_refused() -> None:
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv([])
