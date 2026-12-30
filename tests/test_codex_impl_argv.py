"""Tests for cw.codex_impl._argv: the IMPL turn's launch policy check (#3061)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.codex_impl._argv import ImplArgvPolicyError, require_impl_approval_argv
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


def test_built_argv_passes_the_approval_check(tmp_path: Path) -> None:
    require_impl_approval_argv(_argv(tmp_path))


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
