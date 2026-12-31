"""Ticket snapshot store (RFC 0019 T1, GitHub #3711).

A digest-keyed, content-addressed copy of a ticket as the tracker reported it
at intake, kept under ``state_dir()/ticket_snapshots/<client>/<digest>.json``.
Dispatch re-renders ``.cw/context.json`` from it on every spawn whose row has a
digest. T1 adds the store, the write paths and the render; T2 (#3712) adds
the trust evaluator, the stage-entry refresh and the plan-of-record recovery.

Submodule DAG (patch the submodule, not this package):

- ``_models``: models, caps, digest, failure vocabulary (no cw I/O).
- ``_store``: content-addressed read and write (uses ``_models``).
- ``_render``: ``.cw/context.json`` payload and write (uses ``_store``).
- ``_fetch``: GitHub fetch and stdin document into a snapshot (uses ``_models``).
- ``_record``: store write, author-conflict flag, event and row stamp under
  ``dev_queue_lock``.
- ``_refresh``: stage-entry refresh and current-row fallback (uses ``_record``).
- ``_pending``: ticket documents a session left in its worktree, recorded later
  (uses ``_record`` and ``_refresh``).
- ``_binding``: the one trust evaluator and ``SnapshotContext`` (uses
  ``_refresh``).
- ``_plan``: plan-of-record recovery (uses ``_binding``). NOT re-exported here:
  it imports ``cw.codex_plan._post``, whose package imports this one.
- ``_trust``: the per-comment trust report of ``cw ticket snapshot`` (uses
  ``_binding``). NOT re-exported here: only that command uses it.

Threat model: see ``_models``. Trust: see ``_binding``.
"""

from cw.ticket_snapshot._binding import (
    DEFAULT_SNAPSHOT_CONTEXT,
    BindReason,
    Purpose,
    SnapshotContext,
    binding_reason,
    body_binds,
    body_reason,
    bound_comments,
    context_for_client,
    unbound_resolutions,
)
from cw.ticket_snapshot._fetch import (
    StdinComment,
    StdinDocument,
    parse_stdin_document,
    snapshot_from_document,
    snapshot_from_github,
    snapshot_from_stdin,
)
from cw.ticket_snapshot._models import (
    MAX_COMMENT_BODY_BYTES,
    MAX_COMMENTS,
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_SCHEMA_VERSION,
    RenderFailureCause,
    SnapshotComment,
    SnapshotError,
    SnapshotFailureCause,
    SnapshotRefusedError,
    SnapshotRowMovedError,
    SnapshotUnreadableError,
    SnapshotUntrustedError,
    TicketSnapshot,
    digest_or_none,
    normalize_ticket_id,
)
from cw.ticket_snapshot._pending import (
    append_pending,
    claimed_pending,
    ingest_for_events,
    ingest_for_session,
    ingest_pending,
    keep_failed,
    list_pending,
    record_submission,
    remove_pending,
)
from cw.ticket_snapshot._record import (
    PreviousSnapshot,
    SnapshotRecord,
    carry_conflicts,
    flag_author_conflicts,
    previous_snapshot_status,
    record_snapshot,
    record_snapshot_from_github,
)
from cw.ticket_snapshot._refresh import (
    REFRESH_REASONS,
    RefreshError,
    RefreshReason,
    is_github,
    read_current,
    read_for_stage,
    refresh_snapshot,
    refreshed_since,
    snapshot_for_stage,
)
from cw.ticket_snapshot._render import (
    render_context,
    render_for_task,
    write_context_json,
)
from cw.ticket_snapshot._store import read, snapshot_path, write_snapshot

__all__ = [
    "DEFAULT_SNAPSHOT_CONTEXT",
    "MAX_COMMENTS",
    "MAX_COMMENT_BODY_BYTES",
    "MAX_SNAPSHOT_BYTES",
    "REFRESH_REASONS",
    "SNAPSHOT_SCHEMA_VERSION",
    "BindReason",
    "PreviousSnapshot",
    "Purpose",
    "RefreshError",
    "RefreshReason",
    "RenderFailureCause",
    "SnapshotComment",
    "SnapshotContext",
    "SnapshotError",
    "SnapshotFailureCause",
    "SnapshotRecord",
    "SnapshotRefusedError",
    "SnapshotRowMovedError",
    "SnapshotUnreadableError",
    "SnapshotUntrustedError",
    "StdinComment",
    "StdinDocument",
    "TicketSnapshot",
    "append_pending",
    "binding_reason",
    "body_binds",
    "body_reason",
    "bound_comments",
    "carry_conflicts",
    "claimed_pending",
    "context_for_client",
    "digest_or_none",
    "flag_author_conflicts",
    "ingest_for_events",
    "ingest_for_session",
    "ingest_pending",
    "is_github",
    "keep_failed",
    "list_pending",
    "normalize_ticket_id",
    "parse_stdin_document",
    "previous_snapshot_status",
    "read",
    "read_current",
    "read_for_stage",
    "record_snapshot",
    "record_snapshot_from_github",
    "record_submission",
    "refresh_snapshot",
    "refreshed_since",
    "remove_pending",
    "render_context",
    "render_for_task",
    "snapshot_for_stage",
    "snapshot_from_document",
    "snapshot_from_github",
    "snapshot_from_stdin",
    "snapshot_path",
    "unbound_resolutions",
    "write_context_json",
    "write_snapshot",
]
