"""The codex PLAN review-rounds harness helpers (#4254, #4256).

One concern: the plan texts, station and revision replies, ledger reads and
redispatch setup that the codex PLAN round tests share. Promoted from
``tests/test_codex_plan_revise.py`` and ``tests/test_codex_plan_rounds.py`` so
the decision-park tests reuse them instead of copying them. It imports the
base harness module (``tests.test_codex_plan_run``) only; it never imports a
module that imports it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_runner import CodexRunResult
from cw.dev_queue import load_dev_queue
from cw.models import Stage
from cw.plan_ledger import FindingKind, PlanLedger, read_ledger
from tests._codex_review_helpers import seed_codex_stage_run
from tests._shared.review_builders import reviewer_reply
from tests._shared.ticket_context import (
    issue_api_args,
    issue_envelope_json,
    issue_object_json,
)
from tests._tool_fakes import station_findings_doc, stdin_contains
from tests.test_codex_plan_run import MISSING_TEST_RULE, SID, TICKET, stage_events

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tests._tool_fakes import CodexReply
    from tests.test_codex_plan_run import Harness

PLAN: Final = (
    "## Summary\n\nAdd the widget.\n\n**Scope tier:** small\n\n"
    "## Patterns Found\n\n- none\n\n## Touch-point Contract\n\n- none\n\n"
    "## Files Modified\n\n- src/cw/widget.py (~40 lines)\n\n"
    "## Non-Goals\n\n- none\n\n"
    "## Self-Verified Premises\n\n- X holds — Evidence: y\n\n"
    "## Ambiguities\n\nNO_AMBIGUITIES\n"
)
REVISED: Final = PLAN.replace("Add the widget.", "Add the revised widget.")
LARGE: Final = PLAN.replace("small", "large")
MUST_FIX: Final = "MUST_FIX"
PARKED_AT: Final = "2026-12-15 10:00:00"
REDISPATCHED_AT: Final = "2026-12-15 12:00:00"
RESOLVED_AT: Final = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)

_VIEW: Final = ("issue", "view", TICKET, "--json", "title,body,url,comments")
_CONFORMANCE: Final = "## Pre-flight Resolution Conformance\n\n- R1 [SATISFIED]\n\n"


def stations(
    h: Harness,
    *,
    reviewer: list[CodexReply],
    soundness: CodexRunResult | None = None,
) -> None:
    """Script the Soundness reply (every call) and one Plan Reviewer reply each."""
    h.runner.add(
        stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"),
        soundness or station_findings_doc(PLAN_SOUNDNESS_REVIEWER),
    )
    for reply in reviewer:
        h.runner.add(stdin_contains(f"You are the {PLAN_REVIEWER}"), reply, times=1)


def elsewhere(text: str) -> str:
    """*text* changed in a section no scripted finding names."""
    return text.replace("## Patterns Found\n\n- none", "## Patterns Found\n\n- one")


def must_fix_in_summary() -> CodexRunResult:
    """:func:`must_fix`, naming a line of the plan's ``## Summary`` section."""
    lines = {"line_start": 5, "line_end": 5}
    return station_findings_doc(
        PLAN_REVIEWER, severity=MUST_FIX, plan_fields={**MISSING_TEST_RULE, **lines}
    )


def must_fix(role: str = PLAN_REVIEWER) -> CodexRunResult:
    """A station reply with one MUST_FIX finding."""
    return station_findings_doc(
        role,
        severity=MUST_FIX,
        plan_fields=MISSING_TEST_RULE if role == PLAN_REVIEWER else None,
    )


def clean(role: str = PLAN_REVIEWER) -> CodexReply:
    """A clean station reply; the Plan Reviewer resolves every listed id (#4254)."""
    if role == PLAN_REVIEWER:
        return reviewer_reply()
    return station_findings_doc(role)


def revision(h: Harness, reply: CodexReply, *, times: int | None = None) -> None:
    """Script the findings-revision turn's reply."""
    h.runner.add(stdin_contains(REVISION_HEADER), reply, times=times)


def revision_calls(h: Harness) -> list[dict[str, object]]:
    """Every revision turn the runner saw."""
    return [c for c in h.runner.calls if REVISION_HEADER in str(c["stdin"])]


def errored() -> list[dict[str, object]]:
    """The payloads of every ``stage.errored`` event."""
    return [p for t, p, _ in stage_events() if t == "stage.errored"]


def ledger() -> PlanLedger:
    """The one queue row's stored ledger."""
    (task,) = load_dev_queue().tasks
    stored = read_ledger(task)
    assert stored is not None
    return stored


def take(index: int) -> str:
    """A plan whose text differs for every *index* (a different section hash)."""
    return PLAN.replace("Add the widget.", f"Add widget take {index}.")


def conforming(text: str) -> str:
    """*text* with the conformance section a resolutions-bound revision needs."""
    return text.replace("## Ambiguities", f"{_CONFORMANCE}## Ambiguities")


def open_reply() -> CodexReply:
    """A Plan Reviewer reply keeping every listed id open."""
    return reviewer_reply(default_status="open")


def document(result: CodexRunResult) -> dict[str, Any]:
    """The station reply's ``-o`` document."""
    assert result.output_file_content is not None
    parsed: dict[str, Any] = json.loads(result.output_file_content)
    return parsed


def gap_and_decision() -> CodexRunResult:
    """One review holding a MUST_FIX gap and an open MUST_FIX decision."""
    doc = document(must_fix())
    decision_doc = document(
        station_findings_doc(
            PLAN_REVIEWER, severity=MUST_FIX, plan_fields={"kind": "decision"}
        )
    )
    decision_doc["findings"][0]["summary"] = "Which store holds the widget?"
    doc["findings"].extend(decision_doc["findings"])
    return CodexRunResult(
        returncode=0, stdout="", stderr="", output_file_content=json.dumps(doc)
    )


def gap(stored: PlanLedger) -> Any:
    """The ledger's one gap record."""
    (record,) = [f for f in stored.findings if f.kind is FindingKind.GAP]
    return record


def decision(stored: PlanLedger) -> Any:
    """The ledger's one decision record."""
    (record,) = [f for f in stored.findings if f.kind is FindingKind.DECISION]
    return record


def assert_cw_posted_nothing(h: Harness) -> None:
    """cw launched no post and enqueued none: a PLAN turn posts its own (#4601)."""
    assert h.entries() == []


def row() -> Any:
    """The one queue row."""
    (task,) = load_dev_queue().tasks
    return task


def snapshot(
    h: Harness,
    comments: Sequence[tuple[str, str, str]] = (),
    *,
    body: str | None = None,
    observed: bool = True,
    association: str | None = "OWNER",
) -> None:
    """The GitHub snapshot read a resumed round makes, with *comments*.

    *body* replaces the issue body; *observed* False makes the read fail, so
    the round's tracker state is unobserved. *association* is the issue author's.
    """
    h.gh.reply(*issue_api_args(TICKET), stdout=issue_object_json(association))
    if not observed:
        h.gh.reply(*_VIEW, returncode=1, stderr="gh: unavailable")
        return
    h.gh.reply(*_VIEW, stdout=issue_envelope_json(comments, body=body))


def redispatch(
    h: Harness,
    *,
    comments: Sequence[tuple[str, str, str]] = (),
    body: str | None = None,
    observed: bool = True,
    **updates: object,
) -> None:
    """A second dispatch of the same row: its ledger digest and resolutions kept.

    The first dispatch's draft stays in the worktree, so the second one is a
    resumed round. *updates* override row fields; *comments*, *body* and
    *observed* shape the snapshot (:func:`snapshot`).
    """
    current = row()
    seed_codex_stage_run(
        worktree=h.worktree,
        stage=Stage.PLAN,
        ticket_id=TICKET,
        session_id=SID,
        task_updates={
            "plan_ledger_digest": current.plan_ledger_digest,
            "operator_resolutions": current.operator_resolutions,
            **updates,
        },
    )
    snapshot(h, comments, body=body, observed=observed)


__all__ = [
    "LARGE",
    "MUST_FIX",
    "PARKED_AT",
    "PLAN",
    "REDISPATCHED_AT",
    "RESOLVED_AT",
    "REVISED",
    "assert_cw_posted_nothing",
    "clean",
    "conforming",
    "decision",
    "document",
    "elsewhere",
    "errored",
    "gap",
    "gap_and_decision",
    "ledger",
    "must_fix",
    "must_fix_in_summary",
    "open_reply",
    "redispatch",
    "revision",
    "revision_calls",
    "row",
    "snapshot",
    "stations",
    "take",
]
