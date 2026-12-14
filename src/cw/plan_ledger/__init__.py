"""Plan findings ledger (RFC 0024 P1, GitHub #4245).

A content-addressed, per-ticket ledger of the codex Plan Reviewer's findings,
kept under ``state_dir()/plan_ledgers/<client>/<ticket>/<digest>.json``. The
queue row carries the current file's sha256 in ``TicketTask.plan_ledger_digest``
(dev-queue schema v68). The codex PLAN exits record into it; nothing gates on
finding content in P1.

Submodule DAG (patch the submodule, not this package):

- ``_models``: models, statuses, transitions, caps, failure vocabulary
  (no cw I/O).
- ``_sections``: a finding's plan line to a hashed plan section.
- ``_store``: content-addressed read, write and delete (uses ``_models``).
- ``_record``: ingest, lineages and the compare-and-set row write under
  ``dev_queue_lock`` (uses ``_store`` and ``_sections``).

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
    PLAN_LEDGER_SCHEMA_VERSION,
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerRefusedError,
    LedgerTransitionError,
    LedgerTransitionReason,
    LedgerUntrustedError,
    LedgerUntrustedReason,
    PlanLedger,
    ReviewedFinding,
    canonical_ledger_json,
    enforce_caps,
)
from cw.plan_ledger._record import (
    commit_ledger,
    complete_lineage,
    record_station_review,
)
from cw.plan_ledger._sections import PLAN_FILE_PATHS, PlanSection, section_for
from cw.plan_ledger._store import (
    PLAN_LEDGER_DIR_NAME,
    delete_ledger,
    ledger_path,
    read_ledger,
    write_ledger,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "MAX_EVIDENCE_BYTES",
    "MAX_LEDGER_BYTES",
    "MAX_LEDGER_FINDINGS",
    "PLAN_FILE_PATHS",
    "PLAN_LEDGER_DIR_NAME",
    "PLAN_LEDGER_SCHEMA_VERSION",
    "FindingKind",
    "FindingStatus",
    "LedgerError",
    "LedgerFinding",
    "LedgerRefusedError",
    "LedgerTransitionError",
    "LedgerTransitionReason",
    "LedgerUntrustedError",
    "LedgerUntrustedReason",
    "PlanLedger",
    "PlanSection",
    "ReviewedFinding",
    "canonical_ledger_json",
    "commit_ledger",
    "complete_lineage",
    "delete_ledger",
    "enforce_caps",
    "ledger_path",
    "read_ledger",
    "record_station_review",
    "section_for",
    "write_ledger",
]
