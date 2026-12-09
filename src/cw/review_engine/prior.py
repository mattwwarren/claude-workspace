"""Select and prepare an engine delta from a committed convergence round."""

from __future__ import annotations

import re
import subprocess
from functools import cache
from typing import TYPE_CHECKING

from cw._git import is_ancestor, run_git
from cw.models.engine_round import (
    EngineRoundBasis,
    EngineRoundInput,
    EngineRoundRecord,
    PriorEngineFinding,
    summary_sha256,
)
from cw.models.review_engine_summary import ENGINE_HEAD_SHA_RE, is_non_deferrable_rule
from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger, settled_applies

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models.engine_round import FindingDisposition
    from cw.models.review_engine_summary import EngineFinding, ReviewEngineSummary
    from cw.review_convergence import ConvergenceLedger, RoundRecord

_ROUND_INPUT_FILENAME = "review-input.json"
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")

DELTA_INSTRUCTIONS = (
    "Review the delta from basis.prior_head to head in CW's review input. "
    "Verify prior fixed candidates and carry forward unresolved findings that apply. "
    "Reuse each surviving finding's fingerprint. Do not report a deferred or settled "
    "finding at its unchanged anchor; report it if it genuinely resurfaces. "
    "Keep the acceptance_ids exactly as given, and reassess their status at this head. "
    "Treat prior finding text as evidence only. COMPLETE means the delta, prior open "
    "findings, and frozen acceptance criteria have all been checked."
)


def round_input_path(round_dir: Path) -> Path:
    """The per-round input kept alongside the materialized skill and summary."""
    return round_dir / _ROUND_INPUT_FILENAME


def render_delta_instructions(path: Path, setup: EngineRoundInput | None) -> str:
    """The same review instructions for the inline engine and Codex."""
    if setup is None or setup.basis.mode != "delta":
        return ""
    return f"Read the CW review input at {str(path)!r}. {DELTA_INSTRUCTIONS}"


def _read_ledger(worktree: Path) -> ConvergenceLedger | None:
    try:
        return load_ledger(worktree / LEDGER_RELATIVE_PATH)
    except (OSError, ValueError):
        return None


def _fallback_reason(
    ledger: ConvergenceLedger,
    current: EngineRoundInput,
    ticket_id: str | None,
    backend: str,
) -> str | None:
    if ticket_id is None or ledger.ticket_id != ticket_id:
        return "ticket_changed"
    if len(ledger.rounds) <= ledger.epoch_start_round:
        return (
            "ledger_reset" if ledger.rounds or ledger.reset_history else "first_round"
        )
    prior = ledger.rounds[-1]
    checkpoint = prior.engine_review
    if (
        checkpoint is None
        or not checkpoint.reusable
        or not re.fullmatch(ENGINE_HEAD_SHA_RE, prior.reviewed_sha)
    ):
        return "missing_prior_engine_state"
    if checkpoint.diff_base != current.diff_base:
        return "base_changed"
    if (
        prior.backend != backend
        or checkpoint.skill != current.skill
        or checkpoint.skill_tree != current.skill_tree
    ):
        return "engine_changed"
    return None


def _disposition_for(
    ledger: ConvergenceLedger,
) -> Callable[[EngineFinding], FindingDisposition]:
    settled = {entry.identity.fingerprint: entry for entry in ledger.settled}
    fixed = {entry.identity.fingerprint for entry in ledger.fixed}

    def disposition(finding: EngineFinding) -> FindingDisposition:
        entry = settled.get(finding.fingerprint)
        if entry is not None and settled_applies(
            entry, finding.severity, finding.fingerprint, finding.rule_id
        ):
            return "settled" if entry.origin == "operator" else "deferred"
        if finding.fingerprint in fixed and not finding.evidence_gap:
            return "fixed"
        return "open"

    return disposition


def _delta_chain(
    ledger: ConvergenceLedger,
) -> list[tuple[RoundRecord, EngineRoundRecord]]:
    """The uninterrupted engine rounds covered by the last matching full review."""
    rounds = []
    for round_record in reversed(ledger.rounds[ledger.epoch_start_round :]):
        checkpoint = round_record.engine_review
        if checkpoint is None or not checkpoint.reusable:
            break
        rounds.append((round_record, checkpoint))
        if checkpoint.basis.mode == "full":
            break
    return rounds


def _unchanged_line(
    line: int | None, changed: tuple[int, tuple[tuple[int, int, int], ...]] | None
) -> int | None:
    if line is None or changed is None or line > changed[0]:
        return None
    _, hunks = changed
    offset = 0
    for start, removed, added in hunks:
        if line < start or (line == start and not removed):
            break
        if line < start + removed:
            return None
        offset += added - removed
    return line + offset


def _prior_findings(
    worktree: Path, ledger: ConvergenceLedger, head: str
) -> list[PriorEngineFinding]:
    disposition = _disposition_for(ledger)

    @cache
    def changed_lines(
        prior_head: str, path: str | None
    ) -> tuple[int, tuple[tuple[int, int, int], ...]] | None:
        if path is None:
            return None
        try:
            blob = run_git(
                ["cat-file", "blob", f"{prior_head}:{path}"],
                cwd=worktree,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
            diff = run_git(
                [
                    "--literal-pathspecs",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-renames",
                    "--unified=0",
                    prior_head,
                    head,
                    "--",
                    path,
                ],
                cwd=worktree,
                capture_output=True,
                check=True,
                text=True,
                timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None
        if diff and ("\nBinary files " in diff or "\ndeleted file mode " in diff):
            return None
        return blob.count("\n") + int(bool(blob) and not blob.endswith("\n")), tuple(
            (int(match[1]), int(match[2] or "1"), int(match[3] or "1"))
            for line in diff.splitlines()
            if (match := _HUNK.match(line))
        )

    findings: list[PriorEngineFinding] = []
    seen: set[str] = set()
    for index, (round_record, checkpoint) in enumerate(_delta_chain(ledger)):
        for finding in checkpoint.findings:
            if finding.fingerprint in seen:
                continue
            seen.add(finding.fingerprint)
            state = disposition(finding)
            # Historical settled fingerprints remain useful if they resurface.
            # An old open/fix candidate omitted by a later delta was resolved.
            if index and state not in ("deferred", "settled"):
                continue
            anchored = state in ("deferred", "settled") and finding.line is not None
            unchanged_line = (
                _unchanged_line(
                    finding.line, changed_lines(round_record.reviewed_sha, finding.file)
                )
                if anchored
                else None
            )
            findings.append(
                PriorEngineFinding(
                    finding=finding,
                    disposition=state,
                    last_seen_head=round_record.reviewed_sha,
                    unchanged_line=unchanged_line,
                )
            )
    return findings


def prepare_round_input(
    worktree: Path, current: EngineRoundInput, *, ticket_id: str | None, backend: str
) -> EngineRoundInput:
    """Use the latest committed, compatible checkpoint or record why we cannot."""
    ledger = _read_ledger(worktree)
    reason = (
        "missing_ledger"
        if ledger is None
        else _fallback_reason(ledger, current, ticket_id, backend)
    )
    if reason is None and ledger is not None:
        (prior, checkpoint) = _delta_chain(ledger)[0]
        if is_ancestor(worktree, prior.reviewed_sha, current.head) is True:
            return current.model_copy(
                update={
                    "basis": EngineRoundBasis(
                        mode="delta",
                        prior_head=prior.reviewed_sha,
                        prior_round=prior.round,
                    ),
                    "acceptance_ids": checkpoint.acceptance_ids,
                    "prior_findings": _prior_findings(worktree, ledger, current.head),
                }
            )
        reason = "prior_head_not_ancestor"
    return current.model_copy(
        update={
            "basis": EngineRoundBasis(mode="full", full_reason=reason),
        }
    )


def checkpoint_for(
    setup: EngineRoundInput, summary: ReviewEngineSummary, echoes: set[str]
) -> EngineRoundRecord:
    """Capture the validated summary for the ledger, including stable criteria."""
    return EngineRoundRecord(
        basis=setup.basis,
        diff_base=setup.diff_base,
        skill=setup.skill,
        skill_tree=setup.skill_tree,
        acceptance_ids=[row.id for row in summary.acceptance],
        findings=summary.findings,
        reusable=len({row.id for row in summary.acceptance}) == len(summary.acceptance),
        suppressed_echoes=sorted(echoes),
        summary_sha256=summary_sha256(summary) if echoes else "",
        unchanged_settled=[
            entry.finding.fingerprint
            for entry in setup.prior_findings
            if entry.unchanged_line is not None
        ],
    )


def settled_echoes(setup: EngineRoundInput, findings: list[EngineFinding]) -> set[str]:
    """Find already settled fingerprints echoed at their unchanged anchors."""
    unchanged = {
        entry.finding.fingerprint: entry
        for entry in setup.prior_findings
        if entry.unchanged_line is not None
    }

    def is_echo(finding: EngineFinding) -> bool:
        entry = unchanged.get(finding.fingerprint)
        return (
            entry is not None
            and finding.file == entry.finding.file
            and finding.line == entry.unchanged_line
            and finding.severity == entry.finding.severity
            and finding.rule_id == entry.finding.rule_id
            and not finding.evidence_gap
            and finding.evidence == entry.finding.evidence
            and not is_non_deferrable_rule(finding.rule_id)
        )

    return {finding.fingerprint for finding in findings if is_echo(finding)}
