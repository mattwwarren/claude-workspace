"""Shared builders for the plan scope drift recovery tests (#4042).

Plain functions and constants, no fixtures, so this module is not registered in
``tests/conftest.py`` (precedent: ``scope_grant_builders``). Every builder
agrees on one identity (client ``acme``, ticket ``T-1``, one row
``created_at``), so a receipt and the row built by :func:`make_recovered_task`
belong together by default and a test overrides exactly the field it exercises.
All values are synthetic.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from cw._util import claude_project_dir
from cw.models.scope_recovery import (
    PlanSignature,
    PlanSignatureHold,
    ScopeBlockerBinding,
    ScopeRecoveryReceipt,
    ScopeRetryProof,
)
from cw.models.tasks.ticket_task import TicketTask

# The ``TicketTask`` fields left out of a dump while unset or empty: the sole
# exception to the full-field ``tasks --json`` contract (#1618). A literal on
# purpose, so a new conditionally dumped field fails the full-field guards.
RECOVERY_ONLY_FIELDS: Final[frozenset[str]] = frozenset(
    {"plan_signature", "plan_hold", "scope_recoveries", "park_blocker_digest"}
)

PARK_CLIENT: Final = "acme"
PARK_TICKET: Final = "T-1"
PARK_ROW_CREATED: Final = datetime(2026, 11, 2, tzinfo=UTC)
PARK_PARKED_AT: Final = datetime(2026, 11, 3, tzinfo=UTC)
PARK_APPLIED_AT: Final = datetime(2026, 11, 4, tzinfo=UTC)
PARK_HEAD: Final = "a" * 40
PARK_BASE: Final = "b" * 40
PARK_DIGEST: Final = "d" * 64
PARK_FINGERPRINT: Final = "f" * 64
PARK_PR_URL: Final = "https://github.com/acme/widgets/pull/7"
PARK_WORKTREE: Final = "/work/acme/t-1"
PARK_CLAUDE_SESSION: Final = "0f0e0d0c-1111-2222-3333-444455556666"
# Records captured from a Claude Code plan-stage session, values redacted.
_STATION_RECORDS: Final = (
    Path(__file__).parent.parent / "fixtures" / "claude_plan_station_records.json"
)


def make_plan_signature(**overrides: object) -> PlanSignature:
    """A valid operator signature with keyword overrides."""
    kwargs: dict[str, object] = {
        "plan_fingerprint": PARK_FINGERPRINT,
        "files": ["src/widgets.py"],
        "worktree": PARK_WORKTREE,
        "review_policy": "review-policy",
        "scope_policy": "scope-policy",
        "mechanism": "operator",
        "actor": "octo",
        "human_required": True,
        "signed_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return PlanSignature.model_validate(kwargs)


def make_plan_hold(**overrides: object) -> PlanSignatureHold:
    """A freshly applied, unreviewed and unsigned hold with keyword overrides."""
    kwargs: dict[str, object] = {
        "transition_id": "1" * 32,
        "applied_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return PlanSignatureHold.model_validate(kwargs)


def make_blocker_binding(**overrides: object) -> ScopeBlockerBinding:
    """A valid external blocker binding with keyword overrides."""
    kwargs: dict[str, object] = {
        "session_id": "sess-1",
        "parked_at": PARK_PARKED_AT,
        "blocker_digest": PARK_DIGEST,
        "head_sha": PARK_HEAD,
        "base_branch": "main",
        "bound_base_oid": PARK_BASE,
        "plan_fingerprint": PARK_FINGERPRINT,
        "fence": ["src/widgets.py"],
        "park_extra_files": ["src/upstream.py"],
        "actor": "octo",
        "bound_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return ScopeBlockerBinding.model_validate(kwargs)


def make_retry_proof(**overrides: object) -> ScopeRetryProof:
    """A valid retry proof with keyword overrides."""
    kwargs: dict[str, object] = {
        "blocker_repo": "acme/widgets",
        "blocker_pr": 8,
        "base_branch": "main",
        "bound_base_oid": PARK_BASE,
        "proof_base_oid": "c" * 40,
        "bound_fork_oid": "1" * 40,
        "proof_fork_oid": "2" * 40,
        "blocker_head_oid": "3" * 40,
        "merge_commit": "4" * 40,
        "plan_fingerprint": PARK_FINGERPRINT,
        "review_policy": "review-policy",
        "scope_policy": "scope-policy",
        "proof_extra_files": [],
    }
    kwargs.update(overrides)
    return ScopeRetryProof.model_validate(kwargs)


def make_receipt(**overrides: object) -> ScopeRecoveryReceipt:
    """An open retry receipt with keyword overrides.

    Pass ``action="replan"`` (and ``proof=None``) for a replan receipt.
    """
    kwargs: dict[str, object] = {
        "transition_id": "2" * 32,
        "action": "retry-original-plan",
        "client": PARK_CLIENT,
        "ticket_id": PARK_TICKET,
        "row_created_at": PARK_ROW_CREATED,
        "state": "pending",
        "park_token": f"recovery-{'5' * 64}",
        "parked_at": PARK_PARKED_AT,
        "session_id": "sess-1",
        "blocker_digest": PARK_DIGEST,
        "head_sha": PARK_HEAD,
        "pr_url": PARK_PR_URL,
        "worktree": PARK_WORKTREE,
        "actor": "octo",
        "applied_at": PARK_APPLIED_AT,
        "from_stage": "impl",
        "to_stage": "impl",
        "park_extra_files": ["src/upstream.py"],
        "proof": make_retry_proof(),
    }
    kwargs.update(overrides)
    return ScopeRecoveryReceipt.model_validate(kwargs)


def make_recovered_task(**overrides: object) -> TicketTask:
    """A row with all of :data:`RECOVERY_ONLY_FIELDS` populated."""
    kwargs: dict[str, object] = {
        "ticket_id": PARK_TICKET,
        "client": PARK_CLIENT,
        "created_at": PARK_ROW_CREATED,
        "plan_signature": make_plan_signature(),
        "plan_hold": make_plan_hold(),
        "scope_recoveries": [make_receipt()],
        "park_blocker_digest": PARK_DIGEST,
    }
    kwargs.update(overrides)
    return TicketTask.model_validate(kwargs)


class PlanStationHarness:
    """Writes harness-shaped plan-station records for one parent session.

    *plan* is the text each station reads unless ``spawn`` is given another;
    spawn times are offsets in minutes from *since*.
    """

    def __init__(
        self,
        worktree: Path,
        *,
        plan: str,
        since: datetime = PARK_APPLIED_AT,
        csid: str = PARK_CLAUDE_SESSION,
    ) -> None:
        self._captured = json.loads(_STATION_RECORDS.read_text(encoding="utf-8"))
        self._plan = plan
        self._since = since
        self.project = claude_project_dir(worktree)
        self.subagents = self.project / csid / "subagents"
        self.subagents.mkdir(parents=True)
        self.parent = self.project / f"{csid}.jsonl"
        self.parent.write_text("", encoding="utf-8")

    def record(self, key: str) -> dict[str, object]:
        """A fresh copy of the captured record named *key*."""
        captured: dict[str, object] = copy.deepcopy(self._captured[key])
        return captured

    def _append(self, path: Path, record: object) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def spawn(
        self,
        station: str,
        agent_id: str,
        *,
        minutes: int = 5,
        finished: bool = True,
        reads: list[tuple[str, int, int]] | None = None,
        text: str | None = None,
        meta_type: str | None = None,
    ) -> None:
        """Record one station spawn, its meta file and its Read results."""
        use_id = f"toolu_{agent_id}"
        parent = copy.deepcopy(self._captured["parent_record"])
        stamp = self._since + timedelta(minutes=minutes)
        parent["timestamp"] = stamp.isoformat().replace("+00:00", "Z")
        block = parent["message"]["content"][0]
        block["id"] = use_id
        block["input"]["subagent_type"] = station
        self._append(self.parent, parent)
        meta = copy.deepcopy(self._captured["meta"])
        meta.update(
            {
                "agentType": meta_type or station,
                "toolUseId": use_id,
                "finished": finished,
            }
        )
        (self.subagents / f"agent-{agent_id}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        lines = (self._plan if text is None else text).split("\n")
        total = len(lines)
        transcript = self.subagents / f"agent-{agent_id}.jsonl"
        transcript.write_text("", encoding="utf-8")
        for path, start, count in reads or [("/tmp/plan-for-review.md", 1, total)]:
            record = copy.deepcopy(self._captured["read_record"])
            record["toolUseResult"]["file"] = {
                "filePath": path,
                "content": "\n".join(lines[start - 1 : start - 1 + count]),
                "startLine": start,
                "numLines": count,
                "totalLines": total,
            }
            self._append(transcript, record)
