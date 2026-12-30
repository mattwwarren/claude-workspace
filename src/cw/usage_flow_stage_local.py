"""Stage-local recovery metrics from committed ledger events and IMPL results."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cw.models.usage import UsageStage
from cw.stage_verification.impl_block import GATE_REPAIR_FRICTION_PREFIX

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from cw.models import Session


@dataclass(frozen=True)
class StageLocalCounts:
    """None means the row lacked an observation for this measure."""

    plan_rounds: int | None = None
    plan_revisions_recorded: int | None = None
    deadlock_parks: int | None = None
    decision_parks: int | None = None
    must_fix_by_rule_and_kind: dict[str, int] | None = None
    would_be_downgrades: int | None = None
    applied_downgrades: int | None = None
    impl_repair_turns: int | None = None
    impl_repair_outcomes: dict[str, int] | None = None


def _key(item: Mapping[str, object]) -> str:
    rule, kind = item.get("rule_id"), item.get("kind")
    if rule is None:
        rule = "none"
    elif not isinstance(rule, str) or not re.fullmatch(
        r"C[0-9]{1,2}\.[0-9]{1,2}", rule
    ):
        rule = "other"
    if kind not in ("gap", "decision"):
        kind = "other"
    return f"{rule}/{kind}"


def _repair_outcome(session: Session) -> str | None:
    notes = (session.last_result or {}).get("friction_highlights")
    prefix = f"{GATE_REPAIR_FRICTION_PREFIX}:"
    if isinstance(notes, list):
        for note in notes:
            if isinstance(note, str) and note.startswith(prefix):
                value = note.removeprefix(prefix)
                return value if re.fullmatch("[a-z_]{1,64}", value) else "other"
    if session.usage and UsageStage.IMPL_REPAIR in session.usage.by_stage:
        return "unknown"
    return None


@dataclass
class StageLocalAcc:
    """Accumulate raw counts, tracking known zeros separately."""

    recorded: bool = False
    rounds: int = 0
    revisions: int = 0
    decisions: int = 0
    findings: Counter[str] = field(default_factory=Counter)
    would: int = 0
    applied: int = 0
    observed: bool = False
    repairs: Counter[str] = field(default_factory=Counter)

    def add_ledger_event(self, payload: Mapping[str, object]) -> None:
        self.recorded = True
        action = payload.get("action")
        self.decisions += payload.get("decision_park") is True
        self.revisions += action == "revision"
        if action != "review":
            return
        self.rounds += payload.get("binding") is True
        findings = payload.get("must_fix")
        if not isinstance(findings, list):
            return
        for item in findings:
            if not isinstance(item, dict):
                continue
            self.findings[_key(item)] += 1
            if (
                item.get("outside_delta") is False
                and isinstance(item.get("effective_severity"), str)
                and item["effective_severity"] != "MUST_FIX"
            ):
                self.applied += payload.get("rule_bar_active") is True
                self.would += payload.get("rule_bar_active") is False

    def add_impl_session(self, session: Session) -> None:
        outcome = _repair_outcome(session)
        if outcome is not None:
            self.observed = True
            self.repairs[outcome] += 1
        elif (
            session.last_result is not None
            and session.usage
            and UsageStage.IMPL in session.usage.by_stage
        ):
            self.observed = True

    def counts(self, *, covered: bool, deadlocks: int) -> StageLocalCounts:
        known = covered and self.recorded
        return StageLocalCounts(
            plan_rounds=self.rounds if known else None,
            plan_revisions_recorded=self.revisions if known else None,
            deadlock_parks=deadlocks if known or deadlocks else None,
            decision_parks=self.decisions if known else None,
            must_fix_by_rule_and_kind=dict(sorted(self.findings.items()))
            if known
            else None,
            would_be_downgrades=self.would if known else None,
            applied_downgrades=self.applied if known else None,
            impl_repair_turns=self.repairs.total() if self.observed else None,
            impl_repair_outcomes=dict(sorted(self.repairs.items()))
            if self.observed
            else None,
        )


def _total(values: Iterable[int | None]) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _maps(values: Iterable[dict[str, int] | None]) -> dict[str, int] | None:
    total: Counter[str] | None = None
    for value in values:
        if value is not None:
            if total is None:
                total = Counter()
            total.update(value)
    return dict(sorted(total.items())) if total is not None else None


def sum_counts(items: Iterable[StageLocalCounts]) -> StageLocalCounts:
    """Sum observed rows only."""
    rows = list(items)
    return StageLocalCounts(
        plan_rounds=_total(r.plan_rounds for r in rows),
        plan_revisions_recorded=_total(r.plan_revisions_recorded for r in rows),
        deadlock_parks=_total(r.deadlock_parks for r in rows),
        decision_parks=_total(r.decision_parks for r in rows),
        must_fix_by_rule_and_kind=_maps(r.must_fix_by_rule_and_kind for r in rows),
        would_be_downgrades=_total(r.would_be_downgrades for r in rows),
        applied_downgrades=_total(r.applied_downgrades for r in rows),
        impl_repair_turns=_total(r.impl_repair_turns for r in rows),
        impl_repair_outcomes=_maps(r.impl_repair_outcomes for r in rows),
    )
