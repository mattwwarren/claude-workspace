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


def test_no_comments_no_regress_not_stale(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text("[]")
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["reasons"] == []


def test_comment_after_head_is_stale(tmp_path: Path) -> None:
    """The #1784 incident shape: comment at 23:28:16 EDT, HEAD at 22:53:27 EDT."""
    comments = tmp_path / "comments.json"
    # 23:28:16 EDT = 03:28:16Z the next day.
    comments.write_text(json.dumps([{"createdAt": "2026-08-11T03:28:16Z"}]))
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",  # 02:53:27Z
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is True
    assert "stale_comment_after_head" in verdict["reasons"]


def test_comment_before_head_not_stale(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"createdAt": "2026-08-10T20:00:00Z"}]))
    _code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert verdict["stale"] is False


def test_regressed_into_stage_forces_stale_even_with_no_new_comments(
    tmp_path: Path,
) -> None:
    """#1794 R1: presence of --regressed-into-stage alone is sufficient --
    it is already a per-arrival signal (dispatch clears it after this exact
    stage's spawn), never a cumulative count to threshold against."""
    comments = tmp_path / "comments.json"
    comments.write_text("[]")
    _code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "impl",
    )
    assert verdict["stale"] is True
    assert verdict["reasons"] == ["regressed_to_impl"]


def test_empty_regressed_into_stage_behaves_as_absent(tmp_path: Path) -> None:
    """jq's `// empty` on a null queue_metadata.regressed_into_stage yields an
    empty string, not an omitted flag -- must not be mistaken for "regressed"."""
    comments = tmp_path / "comments.json"
    comments.write_text("[]")
    _code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "",
    )
    assert verdict["stale"] is False
    assert verdict["reasons"] == []


def test_both_signals_fire_together(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"createdAt": "2026-08-11T03:28:16Z"}]))
    _code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "impl",
    )
    assert sorted(verdict["reasons"]) == [
        "regressed_to_impl",
        "stale_comment_after_head",
    ]


def test_accepts_snake_case_created_at_too(tmp_path: Path) -> None:
    """Comments re-materialized by the guard itself use created_at, not createdAt."""
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"created_at": "2026-08-11T03:28:16Z"}]))
    _code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert verdict["stale"] is True


def test_malformed_comments_file_degrades_comment_evidence_only(tmp_path: Path) -> None:
    """#1794 follow-up: a bad --comments-file no longer forces exit 2 -- it
    degrades only the comment-staleness half of the verdict."""
    comments = tmp_path / "comments.json"
    comments.write_text("not json")
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["comments_load_failed"] is True


def test_missing_comments_file_degrades_comment_evidence_only(tmp_path: Path) -> None:
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(tmp_path / "does-not-exist.json"),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["comments_load_failed"] is True


def test_non_list_comments_file_degrades_comment_evidence_only(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps({"comments": []}))
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["comments_load_failed"] is True


def test_malformed_comments_file_does_not_mask_regress_marker(tmp_path: Path) -> None:
    """The money test: a broken comments fetch must not discard an
    independently-sourced, valid --regressed-into-stage signal (GitHub #1794
    follow-up -- this is the exact defect class the ticket exists to fix,
    reintroduced under a narrower trigger by the original exit-2 design)."""
    comments = tmp_path / "comments.json"
    comments.write_text("not json")
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "impl",
    )
    assert code == 0
    assert verdict["stale"] is True
    assert verdict["reasons"] == ["regressed_to_impl"]
    assert verdict["comments_load_failed"] is True


def test_malformed_head_commit_at_exits_2(tmp_path: Path) -> None:
    """Fail open on an unparseable git timestamp, same convention as a
    malformed comments file — the caller treats exit 2 as "cannot determine"."""
    comments = tmp_path / "comments.json"
    comments.write_text("[]")
    code, _verdict = _run(
        "--head-commit-at",
        "not-a-timestamp",
        "--comments-file",
        str(comments),
    )
    assert code == 2


def test_missing_comments_field_in_entry_is_skipped_not_fatal(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"body": "no timestamp here"}]))
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False


def test_verdict_reports_newest_comment_and_head(tmp_path: Path) -> None:
    """The verdict is the operator-facing audit surface: it must echo both
    timestamps it compared, plus the raw regress marker it was handed."""
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps(
            [
                {"createdAt": "2026-08-09T10:00:00Z"},
                {"createdAt": "2026-08-11T03:28:16Z"},
                {"createdAt": "2026-08-10T10:00:00Z"},
            ]
        )
    )
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "impl",
    )
    assert code == 0
    assert verdict["head_commit_at"] == "2026-08-10T22:53:27-04:00"
    assert verdict["newest_comment_at"] == "2026-08-11T03:28:16Z"
    assert verdict["regressed_into_stage"] == "impl"


def test_newest_comment_at_is_null_when_no_timestamps(tmp_path: Path) -> None:
    comments = tmp_path / "comments.json"
    comments.write_text("[]")
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["newest_comment_at"] is None
    assert verdict["regressed_into_stage"] == ""


def test_check_impl_guard_staleness_declares_cw_script_version_header() -> None:
    """Line 2 (index 1) carries the marker the #2141 resolvers grep for.

    Version 2 (#2438 MUST_FIX A): the operator-authority comment filter is a
    real behaviour change, so this pins the bumped minimum directly rather
    than the shared ``GUARD_MARKER_CURRENT`` fixture (v1), which is now a
    stale case for this script specifically.
    """
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "# cw-script-version: 2"


def test_agent_authored_comment_after_head_is_not_stale(tmp_path: Path) -> None:
    """Operator-authority filter (#2438 MUST_FIX A): a comment carrying the
    pipeline's own `<!-- cw-agent-authored -->` marker must not trip
    stale_comment_after_head, even though it postdates HEAD."""
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps(
            [
                {
                    "createdAt": "2026-08-11T03:28:16Z",
                    "body": "Routine status update.\n\n<!-- cw-agent-authored -->",
                }
            ]
        )
    )
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["reasons"] == []
    assert verdict["newest_comment_at"] is None


def test_operator_comment_after_head_is_stale_and_agent_comment_does_not_mask_it(
    tmp_path: Path,
) -> None:
    """An operator-authority comment still trips stale_comment_after_head; a
    later-timestamped agent-authored comment in the same file must not be
    picked as `newest_comment_at` instead of it."""
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps(
            [
                {
                    "createdAt": "2026-08-11T03:00:00Z",
                    "body": "Resolved the merge conflict, please retry.",
                },
                {
                    "createdAt": "2026-08-11T05:00:00Z",
                    "body": "Automated status.\n\n<!-- cw-agent-authored -->",
                },
            ]
        )
    )
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is True
    assert verdict["reasons"] == ["stale_comment_after_head"]
    assert verdict["newest_comment_at"] == "2026-08-11T03:00:00Z"


# ---------------------------------------------------------------------------
# #2794: the finalize review-findings comment. Delivery to the regressed IMPL
# run is the doc carve-out in auto-dev-impl-appendix.md, not this script, which
# stays unchanged: the regress alone forces stale, and every agent-authored
# comment stays out of the operator-authority comparison.
# ---------------------------------------------------------------------------

_FINALIZE_FINDINGS_BODY = (
    "## Blocking Review Findings\n\n"
    "### Finalize ship-it gate findings\n\n"
    "```\n"
    "gate: Step 8 ship-it\n"
    "details: "
    + "MUST_FIX src/cw/x.py:12 the handler swallows the error path. " * 12
    + "\n```\n\n<!-- cw-agent-authored -->"
)


def test_finalize_findings_comment_with_regress_is_stale_on_the_regress_only(
    tmp_path: Path,
) -> None:
    """The findings post never counts as an operator comment; the regress
    marker alone is what forces the fresh IMPL attempt."""
    assert len(_FINALIZE_FINDINGS_BODY) > 500
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps(
            [
                {
                    "author": "me",
                    "created_at": "2026-08-11T03:28:16Z",
                    "body": _FINALIZE_FINDINGS_BODY,
                }
            ]
        )
    )
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
        "--regressed-into-stage",
        "impl",
    )
    assert code == 0
    assert verdict["stale"] is True
    assert verdict["reasons"] == ["regressed_to_impl"]
    assert verdict["newest_comment_at"] is None


def test_unrelated_agent_comments_without_regress_stay_not_stale(
    tmp_path: Path,
) -> None:
    """A Pending Verification Scan and a bare-marker comment postdating HEAD
    are still agent analysis, not operator authority."""
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps(
            [
                {
                    "author": "me",
                    "created_at": "2026-08-11T03:28:16Z",
                    "body": "## Pending Verification Scan\n- premise\n\n"
                    "<!-- cw-agent-authored -->",
                },
                {
                    "author": "me",
                    "created_at": "2026-08-11T04:00:00Z",
                    "body": "status note\n\n<!-- cw-agent-authored -->",
                },
            ]
        )
    )
    code, verdict = _run(
        "--head-commit-at",
        "2026-08-10T22:53:27-04:00",
        "--comments-file",
        str(comments),
    )
    assert code == 0
    assert verdict["stale"] is False
    assert verdict["reasons"] == []
    assert verdict["newest_comment_at"] is None


def test_claimed_ids_do_not_change_verdict(tmp_path: Path) -> None:
    """#4598: a comment a session reported posting still counts as newer."""
    comment_id = "IC_kwDORXDxKc8AAAAB5JTa6A"
    context = tmp_path / ".claude" / "cw-context.json"
    context.parent.mkdir()
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps([{"id": comment_id, "createdAt": "2026-08-11T03:28:16Z"}])
    )
    verdicts = []
    for metadata in (
        {},
        {"posted_comment_ids": [comment_id], "posted_comment_hold": True},
    ):
        context.write_text(json.dumps({"queue_metadata": metadata}))
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--head-commit-at",
                "2026-08-10T22:53:27-04:00",
                "--comments-file",
                str(comments),
            ],
            capture_output=True,
            text=True,
            check=True,
            cwd=tmp_path,
        )
        verdicts.append(json.loads(result.stdout))
    assert verdicts[0] == verdicts[1]
    assert verdicts[0]["reasons"] == ["stale_comment_after_head"]
