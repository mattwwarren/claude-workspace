"""``cw plan-comment``: print a codex PLAN ticket comment, post nothing (#4601).

``--decision-park`` through a real PLAN run is in
``tests/test_codex_plan_decisions.py``; the wording is in
``tests/test_codex_plan_post.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.codex_plan import draft_body
from cw.codex_plan._post import PARK_HEADER, PLAN_POST_HEADER
from cw.codex_plan._result import write_plan_draft
from cw.config import get_client
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import Stage
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    LeadingBlock,
    compute_plan_draft_fingerprint,
    render_leading_block,
)
from cw.plan_ledger import DecisionPark, ledger_path
from cw.plan_questions import PLAN_QUESTIONS_RELATIVE_PATH
from cw.plan_review import decision_park_heading
from cw.worktree import worktree_path_for
from tests._git_sandbox import git
from tests._shared.plan_ledger_builders import make_ledger_finding, seed_ledger
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

_SMALL = "## Summary\n\nThe plan.\n\n**Scope tier:** small\n"
_LARGE = _SMALL.replace("small", "large")
_ITEMS = {
    "ambiguities": [{"question": "Which store?"}, {"question": "Which cache?"}],
    "premises": [{"claim": "The API is stable"}],
}


@pytest.fixture(autouse=True)
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The turn's directory, with the ``acme`` client configured."""
    install_acme_client(tmp_path, monkeypatch)
    root = tmp_path / "wt"
    (root / ".cw").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


def _write(root: Path, draft: str, questions: object = None) -> None:
    (root / PLAN_DRAFT_RELATIVE_PATH).write_text(draft, encoding="utf-8")
    if questions is not None:
        path = root / PLAN_QUESTIONS_RELATIVE_PATH
        path.write_text(json.dumps(questions), encoding="utf-8")


def _invoke(*args: str, client: str | None = ACME) -> Result:
    chosen = [] if client is None else ["-c", client]
    return CliRunner().invoke(main, ["plan-comment", ACME_TICKET, *chosen, *args])


def _text(*args: str, client: str | None = ACME) -> str:
    result = _invoke(*args, client=client)
    assert result.exit_code == 0, result.output
    assert result.stdout.rstrip().splitlines()[-1] == AGENT_COMMENT_MARKER
    return result.stdout


def _approved(fingerprint: str) -> None:
    seed_queue(
        [
            make_task(
                stage=Stage.PLAN,
                plan_approved_at=datetime(2026, 11, 1, tzinfo=UTC),
                plan_approved_fingerprint=fingerprint,
            )
        ]
    )


def test_open_items_print_a_numbered_park(worktree: Path) -> None:
    _write(worktree, _SMALL, _ITEMS)
    text = _text()
    lines = text.splitlines()
    assert lines[0] == PARK_HEADER
    assert lines[2].startswith("Draft fingerprint: `")
    assert "1. Which store?\n2. Which cache?\n3. The API is stable\n" in text
    assert text.index("### How to answer") < text.index("### Draft plan")
    assert "The plan." in text


def test_a_small_draft_with_no_items_is_a_plan_post(worktree: Path) -> None:
    _write(worktree, _SMALL, {"ambiguities": [], "premises": []})
    text = _text()
    assert text.splitlines()[0] == PLAN_POST_HEADER
    assert "Approval requested" not in text


def test_an_unapproved_large_draft_asks_for_approval(worktree: Path) -> None:
    _write(worktree, _LARGE)
    text = _text()
    assert text.splitlines()[0] == PARK_HEADER
    assert "### Approval requested" in text


def test_the_rows_approval_of_this_draft_makes_it_a_plan_post(worktree: Path) -> None:
    _approved(compute_plan_draft_fingerprint(_LARGE))
    _write(worktree, _LARGE)
    assert _text().splitlines()[0] == PLAN_POST_HEADER


def test_an_approval_of_another_draft_shows_both_fingerprints(worktree: Path) -> None:
    _approved("c" * 64)
    _write(worktree, _LARGE)
    text = _text()
    assert text.splitlines()[0] == PARK_HEADER
    assert "c" * 64 in text
    assert compute_plan_draft_fingerprint(_LARGE) in text


def test_a_fingerprint_with_no_approval_time_is_no_approval(worktree: Path) -> None:
    fingerprint = compute_plan_draft_fingerprint(_LARGE)
    seed_queue([make_task(stage=Stage.PLAN, plan_approved_fingerprint=fingerprint)])
    _write(worktree, _LARGE)
    assert "### Approval requested" in _text()


def test_plan_only_never_prints_a_park(worktree: Path) -> None:
    _write(worktree, _SMALL, _ITEMS)
    text = _text("--plan-only")
    assert text.splitlines()[0] == PLAN_POST_HEADER
    assert PARK_HEADER not in text


def test_the_fingerprint_is_the_one_cw_computes_after_the_turn(worktree: Path) -> None:
    edited = (
        render_leading_block(LeadingBlock(scan_round=1))
        + "<!-- plan-spec-reviewed: 2020-01-01 v2 -->\n"
        + _SMALL
    )
    _write(worktree, edited)
    text = _text()
    path = write_plan_draft(worktree, edited, book=LeadingBlock(scan_round=2))
    written = compute_plan_draft_fingerprint(path.read_text(encoding="utf-8"))
    assert f"Draft fingerprint: `{written}`" in text
    assert "plan-spec-reviewed" not in text


@pytest.mark.parametrize("draft", [None, "", "  \n"], ids=["missing", "empty", "blank"])
def test_no_draft_exits_1(worktree: Path, draft: str | None) -> None:
    if draft is not None:
        _write(worktree, draft)
    result = _invoke()
    assert result.exit_code == 1
    assert "plan draft at" in result.output


def test_an_undecodable_draft_exits_1(worktree: Path) -> None:
    (worktree / PLAN_DRAFT_RELATIVE_PATH).write_bytes(b"\xff\xfe")
    result = _invoke()
    assert result.exit_code == 1
    assert "UnicodeDecodeError" in result.output


def test_an_invalid_questions_file_exits_1(worktree: Path) -> None:
    _write(worktree, _SMALL, {"ambiguities": "none"})
    result = _invoke()
    assert result.exit_code == 1
    assert PLAN_QUESTIONS_RELATIVE_PATH.name in result.output


def test_the_client_comes_from_the_context_file(worktree: Path) -> None:
    _write(worktree, _SMALL)
    no_client = _invoke(client=None)
    assert no_client.exit_code == 2
    context = worktree / ".claude" / "cw-context.json"
    context.parent.mkdir()
    context.write_text(json.dumps({"client": ACME}), encoding="utf-8")
    assert _text(client=None).splitlines()[0] == PLAN_POST_HEADER


# --- --decision-park -----------------------------------------------------------

_FIRST, _CARRIED = "PF-aaaaaaaa-1", "PF-aaaaaaaa-2"
_PARKED_AT = datetime(2026, 11, 1, tzinfo=UTC)


def _seed_park(root: Path | None, *, first: str = "open", carried: str = "open") -> str:
    """A row whose ledger parked a decision and a carried one, as park 2."""
    digest = seed_ledger(
        make_ledger_finding(
            _FIRST, kind="decision", summary="Pick a store", status=first
        ),
        ticket_id=ACME_TICKET,
        client=ACME,
        carried_obligations=(
            make_ledger_finding(
                _CARRIED, kind="decision", summary="Pick a cache", status=carried
            ),
        ),
        decision_park=DecisionPark(
            ordinal=2, parked_at=_PARKED_AT, finding_ids=(_FIRST, _CARRIED)
        ),
    )
    worktree_path = None if root is None else str(root)
    seed_queue(
        [
            make_task(
                stage=Stage.PLAN,
                plan_ledger_digest=digest,
                worktree_path=worktree_path,
            )
        ]
    )
    return digest


def test_the_decision_park_is_printed_with_its_exact_ids(
    worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = _seed_park(worktree)
    _write(worktree, _LARGE)
    before = queue_row().model_dump(mode="json")
    files = sorted(worktree.rglob("*"))
    ledger = ledger_path(ACME, ACME_TICKET, digest).read_bytes()
    monkeypatch.chdir(tmp_path)
    text = _text("--decision-park")
    assert text.splitlines()[0] == PARK_HEADER
    assert f"\n\n{decision_park_heading(2)}\n" in text
    assert text.index("1. Pick a store") < text.index("2. Pick a cache")
    assert "in order: `R2.A1`, `R2.A2`." in text
    assert f"cw dev-queue resolve {ACME_TICKET} -c {ACME} --file <decisions.md>" in text
    assert draft_body(_LARGE).strip() in text
    assert queue_row().model_dump(mode="json") == before
    assert sorted(worktree.rglob("*")) == files
    assert ledger_path(ACME, ACME_TICKET, digest).read_bytes() == ledger


def test_an_answered_item_keeps_its_number(worktree: Path) -> None:
    _seed_park(worktree, first="resolved")
    _write(worktree, _SMALL)
    text = _text("--decision-park")
    assert "1. Pick a store" in text
    assert "2. Pick a cache" in text


def test_the_draft_is_read_from_the_branch_derived_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatch stamps no ``worktree_path``: the branch's worktree is the one read."""
    _seed_park(None)
    branch = f"dev/{ACME_TICKET}"
    derived = worktree_path_for(get_client(ACME), branch)
    derived.mkdir(parents=True)
    git(derived, "init", "-q", "-b", branch)
    git(derived, "commit", "-q", "--allow-empty", "-m", "base")
    (derived / ".cw").mkdir()
    _write(derived, _SMALL)
    monkeypatch.chdir(tmp_path)
    text = _text("--decision-park")
    assert "1. Pick a store" in text
    assert draft_body(_SMALL).strip() in text


def _no_row(_root: Path) -> None:
    seed_queue([])


def _no_park(root: Path) -> None:
    seed_queue([make_task(stage=Stage.PLAN, worktree_path=str(root))])


def _answered_park(root: Path) -> None:
    _seed_park(root, first="resolved", carried="resolved")


def _no_draft(root: Path) -> None:
    _seed_park(root)
    (root / PLAN_DRAFT_RELATIVE_PATH).unlink()


@pytest.mark.parametrize(
    ("seed", "needle"),
    [
        (_no_row, "no dev-queue row"),
        (_no_park, "has no open decision park"),
        (_answered_park, "has no open decision park"),
        (_no_draft, "no readable plan draft"),
    ],
)
def test_no_printable_decision_park_exits_1(
    worktree: Path, seed: Callable[[Path], None], needle: str
) -> None:
    _write(worktree, _SMALL)
    seed(worktree)
    result = _invoke("--decision-park")
    assert result.exit_code == 1
    assert needle in result.output


def test_a_park_naming_a_lost_finding_exits_1(worktree: Path) -> None:
    """The item numbers are positional, so a gap would renumber the rest."""
    _write(worktree, _SMALL)
    digest = seed_ledger(
        make_ledger_finding(_FIRST, kind="decision"),
        ticket_id=ACME_TICKET,
        client=ACME,
        decision_park=DecisionPark(
            ordinal=1, parked_at=_PARKED_AT, finding_ids=(_CARRIED, _FIRST)
        ),
    )
    seed_queue(
        [
            make_task(
                stage=Stage.PLAN,
                plan_ledger_digest=digest,
                worktree_path=str(worktree),
            )
        ]
    )
    result = _invoke("--decision-park")
    assert result.exit_code == 1
    assert f"the ledger lacks: {_CARRIED}" in result.output


def test_a_row_with_no_worktree_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_park(None)
    monkeypatch.setattr(
        "cw.cli.plan_comment.resolve_task_worktree", lambda _row, _cfg: None
    )
    result = _invoke("--decision-park")
    assert result.exit_code == 1
    assert "no worktree found" in result.output


def test_decision_park_with_plan_only_is_a_usage_error() -> None:
    result = _invoke("--decision-park", "--plan-only")
    assert result.exit_code == 2
    assert "cannot be used together" in result.output
