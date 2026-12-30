"""Unit tests for the deterministic impl-guard staleness/regress verdict (#1794).

Structural sibling of tests/test_check_plan_scope_conformance.py — same
argparse-in/JSON-verdict-out shape, same script location convention.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".claude"
    / "scripts"
    / "check_impl_guard_staleness.py"
)


def _run(*args: str) -> tuple[int, dict[str, Any]]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, Any] = json.loads(result.stdout) if result.stdout.strip() else {}
    return result.returncode, payload


_HEAD_AT = "2026-08-10T22:53:27-04:00"


def test_no_regress_is_not_stale() -> None:
    code, verdict = _run("--head-commit-at", _HEAD_AT)
    assert code == 0
    assert verdict == {
        "stale": False,
        "reasons": [],
        "head_commit_at": _HEAD_AT,
        "regressed_into_stage": "",
    }


def test_regressed_into_stage_forces_stale() -> None:
    """#1794 R1: presence of --regressed-into-stage alone is sufficient --
    it is already a per-arrival signal (dispatch clears it after this exact
    stage's spawn), never a cumulative count to threshold against."""
    code, verdict = _run("--head-commit-at", _HEAD_AT, "--regressed-into-stage", "impl")
    assert code == 0
    assert verdict == {
        "stale": True,
        "reasons": ["regressed_to_impl"],
        "head_commit_at": _HEAD_AT,
        "regressed_into_stage": "impl",
    }


@pytest.mark.parametrize("marker", ["", "  "])
def test_blank_regressed_into_stage_behaves_as_absent(marker: str) -> None:
    """jq's `// empty` on a null queue_metadata.regressed_into_stage yields an
    empty string, not an omitted flag -- must not be mistaken for "regressed"."""
    _code, verdict = _run(
        "--head-commit-at", _HEAD_AT, "--regressed-into-stage", marker
    )
    assert verdict["stale"] is False
    assert verdict["reasons"] == []


@pytest.mark.parametrize("head_at", ["not-a-timestamp", " "])
def test_malformed_head_commit_at_exits_2(head_at: str) -> None:
    """The caller treats exit 2 as "cannot determine" and fails open."""
    code, _verdict = _run("--head-commit-at", head_at)
    assert code == 2


@pytest.mark.parametrize("head_at", ["2026-08-11T02:53:27Z", "2026-08-11T02:53:27"])
def test_other_iso_flavours_of_head_are_accepted(head_at: str) -> None:
    assert _run("--head-commit-at", head_at)[0] == 0


def test_the_script_takes_no_comments(tmp_path: Path) -> None:
    """#4654: a ticket comment newer than HEAD no longer reaches the verdict."""
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"createdAt": "2099-01-01T00:00:00Z"}]))
    code, verdict = _run("--head-commit-at", _HEAD_AT, "--comments-file", str(comments))
    assert (code, verdict) == (2, {})
    assert "comment_at" not in SCRIPT.read_text(encoding="utf-8")


def test_check_impl_guard_staleness_declares_cw_script_version_header() -> None:
    """Line 2 (index 1) carries the marker the #2141 resolvers grep for.

    Version 3 (#4654): the comment inputs are gone, so an older copy is stale.
    """
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "# cw-script-version: 3"
