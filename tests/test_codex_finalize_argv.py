"""Tests for cw.codex_finalize._argv: the FINALIZE turn's launch policy check."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.codex_finalize._argv import (
    FinalizeArgvPolicyError,
    require_finalize_approval_argv,
)
from cw.codex_runner import build_codex_exec_argv

if TYPE_CHECKING:
    from pathlib import Path


def _argv(tmp_path: Path) -> list[str]:
    return build_codex_exec_argv(
        model="gpt-x",
        reasoning_effort="high",
        schema_path=tmp_path / "schema.json",
        output_path=tmp_path / "out.json",
    )


def test_the_built_argv_satisfies_the_policy_check(tmp_path: Path) -> None:
    require_finalize_approval_argv(_argv(tmp_path))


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
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv([*_argv(tmp_path), *override])


def test_an_empty_argv_is_refused() -> None:
    with pytest.raises(FinalizeArgvPolicyError):
        require_finalize_approval_argv([])
