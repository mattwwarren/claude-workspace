"""Plan findings ledger (RFC 0024 P1, GitHub #4245).

A content-addressed, per-ticket ledger of the codex Plan Reviewer's findings,
kept under ``state_dir()/plan_ledgers/<client>/<ticket>/<digest>.json``. The
queue row carries the current file's sha256 in ``TicketTask.plan_ledger_digest``
(dev-queue schema v68). Both plan lanes record into it (the codex PLAN exits
and, from P8, the Claude-native lane through ``cw dev-queue plan-ledger``,
which also keeps the lane's ``revisions_used``), and from P3
(#4254) its open blocking gaps and decisions gate plan approval. From P4
(#4256) an open decision parks for the developer, and the ledger keeps that
park (``decision_park``) so an answer can be attributed to it.

Submodule DAG (patch the submodule, not this package):

- ``_models``: models, statuses, transitions, caps, failure vocabulary
  (no cw I/O).
- ``_sections``: a finding's plan line to a hashed plan section.
- ``_review``: the review round state machine: statuses, the delta basis,
  gating, decision-answer coercion and deadlock (pure; uses ``_models`` and
  ``_sections``).
- ``_store``: content-addressed read, write and delete (uses ``_models``).
- ``_events``: best-effort flow counts after a commit (uses ``_review``).
- ``_record``: ingest, lineages, the decision park record and the
  compare-and-set row write under ``dev_queue_lock`` (uses ``_store``,
  ``_sections`` and ``_review``).
- ``_obligations``: the open SHOULD_FIX findings an implementation and a code
  review must see, selected and rendered once (uses ``_store``; #4255).

This package never imports ``cw.codex_plan``; the codex PLAN exits call it.

Trust model: the same as ``cw.ticket_snapshot``. A ledger file's bytes must
hash to the row digest, so an edit to the file is detected; a process that
can rewrite both the state directory and the queue file is out of scope. An
untrusted ledger is never repaired, quarantined or restarted: the caller
fails closed. A refused write (a cap, an OSError, a lock timeout, a stale
compare-and-set) keeps the previous ledger and row digest; nothing is
truncated.
"""

from cw.plan_ledger._models import (
    ALLOWED_TRANSITIONS,
    MAX_EVIDENCE_BYTES,
    MAX_LEDGER_BYTES,
    MAX_LEDGER_FINDINGS,
    OBLIGATION_SEVERITY,
    PLAN_LEDGER_SCHEMA_VERSION,
    DecisionPark,
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerRefusedError,
    LedgerTransitionError,
    LedgerTransitionReason,
    LedgerUntrustedError,
    LedgerUntrustedReason,
    ParkDirective,
    PlanLedger,
    ReviewedFinding,
    SettledLine,
    canonical_ledger_json,
    enforce_caps,
)
from cw.plan_ledger._obligations import (
    HANDLED_LINE,
    MAX_OBLIGATION_FIELD_BYTES,
    NOT_NEEDED_LINE,
    OUT_OF_SCOPE_LINE,
    PLAN_OBLIGATIONS_UNREADABLE,
    SCOPE_OWNER_ACTION,
    PlanObligations,
    open_obligations,
    plan_obligations,
    review_obligations_text,
)
from cw.plan_ledger._record import (
    commit_ledger,
    complete_lineage,
    current_ledger,
    record_decision_park,
    record_revision,
    record_station_review,
    reset_revisions,
)
from cw.plan_ledger._review import (
    HELD_DISPUTE_LIMIT,
    STUCK_ROUND_LIMIT,
    FindingStatusReport,
    ParkItems,
    apply_statuses,
    approval_pending,
    blocking_gaps,
    changed_sections,
    coerce_decision_statuses,
    deadlocked,
    duplicated_reopenings,
    gating_severity,
    ignored_statuses,
    in_delta,
    new_must_fix,
    open_decisions,
    open_ids,
    park_items,
    record_section,
    release_deadlock,
    reopenable_ids,
    settle_round,
    status_errors,
)
from cw.plan_ledger._sections import (
    PLAN_FILE_PATHS,
    PlanSection,
    delta_section_for,
    plan_sections,
    section_for,
)
from cw.plan_ledger._store import (
    PLAN_LEDGER_DIR_NAME,
    delete_ledger,
    ledger_path,
    read_ledger,
    write_ledger,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "HANDLED_LINE",
    "HELD_DISPUTE_LIMIT",
    "MAX_EVIDENCE_BYTES",
    "MAX_LEDGER_BYTES",
    "MAX_LEDGER_FINDINGS",
    "MAX_OBLIGATION_FIELD_BYTES",
    "NOT_NEEDED_LINE",
    "OBLIGATION_SEVERITY",
    "OUT_OF_SCOPE_LINE",
    "PLAN_FILE_PATHS",
    "PLAN_LEDGER_DIR_NAME",
    "PLAN_LEDGER_SCHEMA_VERSION",
    "PLAN_OBLIGATIONS_UNREADABLE",
    "SCOPE_OWNER_ACTION",
    "STUCK_ROUND_LIMIT",
    "DecisionPark",
    "FindingKind",
    "FindingStatus",
    "FindingStatusReport",
    "LedgerError",
    "LedgerFinding",
    "LedgerRefusedError",
    "LedgerTransitionError",
    "LedgerTransitionReason",
    "LedgerUntrustedError",
    "LedgerUntrustedReason",
    "ParkDirective",
    "ParkItems",
    "PlanLedger",
    "PlanObligations",
    "PlanSection",
    "ReviewedFinding",
    "SettledLine",
    "apply_statuses",
    "approval_pending",
    "blocking_gaps",
    "canonical_ledger_json",
    "changed_sections",
    "coerce_decision_statuses",
    "commit_ledger",
    "complete_lineage",
    "current_ledger",
    "deadlocked",
    "delete_ledger",
    "delta_section_for",
    "duplicated_reopenings",
    "enforce_caps",
    "gating_severity",
    "ignored_statuses",
    "in_delta",
    "ledger_path",
    "new_must_fix",
    "open_decisions",
    "open_ids",
    "open_obligations",
    "park_items",
    "plan_obligations",
    "plan_sections",
    "read_ledger",
    "record_decision_park",
    "record_revision",
    "record_section",
    "record_station_review",
    "release_deadlock",
    "reopenable_ids",
    "reset_revisions",
    "review_obligations_text",
    "section_for",
    "settle_round",
    "status_errors",
    "write_ledger",
]
