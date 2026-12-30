"""Top-level persisted state model: CwState.

Depends on ``cw.models.enums`` and ``cw.models.session`` — the DAG leaf. See
``cw.models.__init__`` for the full ordering. Also imports
``cw.exceptions``, which reaches back into ``cw.models`` only under
``TYPE_CHECKING``, so no runtime cycle.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from cw.exceptions import AmbiguousSessionIdentifierError
from cw.models.enums import SessionStatus
from cw.models.session import Session

# Schema versions for persisted state. Bump when making a breaking change
# to the on-disk layout; add a migration in `cw._config_migrate.migrate_cw_state`
# or `cw.dev_queue.migrate_dev_queue` to handle older versions.
# v6: added Session.idle_observation_count (GitHub #545).
# v7: added Session.reap_reason (GitHub #380).
# v8: added Session.reap_proposed_at (GitHub #555).
# v9: added Session.lane (GitHub #594).
# v10: added Session.stage (GitHub #612).
# v11: added Session.local_liveness (GitHub #888).
# v12: added Session.consecutive_salvage_skips (#974).
# v13: added Session.liveness_bucket (GitHub #1001, RFC 0008 W2).
# v14: local_liveness.start_time_ns reference point changed from
#      boot-relative (/proc) to epoch-relative (psutil.create_time); stale
#      pre-v14 handles are cleared on migration so they don't false-positive
#      as "dead" against a live process re-read in the new format (GitHub #921).
# v15: added Session.consecutive_park_vetoes (#1445).
# v16: added Session.last_result_source (RFC 0012 S2, #1456).
# v17: added Session.consecutive_sentinel_mismatch_vetoes (#1449).
# v18: added Session.liveness_attention_next_eligible_at (#1858).
# v19: added LocalLivenessHandle.backend (#2369).
# v20: added Session.usage (#3063, RFC 0018 C4) — per-stage and per-model token
#      totals plus an availability state; None for sessions that recorded none.
# v21: retired SessionPurpose idea/debt coerced to impl (#2130, RFC 0013 A2).
# v22: retire session origin and drop legacy interactive rows (#2132).
# v23: retire interactive timing fields and preserve the latest surface binding.
CW_STATE_SCHEMA_VERSION = 23


class CwState(BaseModel):
    """Persisted state across all sessions."""

    # NOT extra=forbid — persisted/runtime state, see #1200
    schema_version: int = CW_STATE_SCHEMA_VERSION
    sessions: list[Session] = Field(default_factory=list)

    def active_sessions(self) -> list[Session]:
        return [s for s in self.sessions if s.status == SessionStatus.ACTIVE]

    def backgrounded_sessions(self) -> list[Session]:
        return [s for s in self.sessions if s.status == SessionStatus.BACKGROUNDED]

    def idled_sessions(self) -> list[Session]:
        return [s for s in self.sessions if s.status == SessionStatus.IDLE]

    def find_session(self, client: str, purpose: str) -> Session | None:
        """Find the most recent session for a client+purpose combo."""
        matches = [
            s
            for s in self.sessions
            if s.client == client
            and s.purpose == purpose
            and s.status != SessionStatus.COMPLETED
        ]
        if not matches:
            return None
        return max(matches, key=lambda s: s.started_at)

    # A new caller (direct or indirect) must be captured by
    # tests/test_ambiguous_session_lookup_guard.py's exhaustive AST-scan
    # allowlist -- the test fails until the new call site is classified as
    # id-only or user-name-reachable.
    def find_by_name_or_id(self, identifier: str) -> Session | None:
        """Find a session by ID or by name (client/label).

        An id is unique, so an id match resolves immediately. A name repeats
        across retries by design; when it matches more than one session this
        raises :class:`~cw.exceptions.AmbiguousSessionIdentifierError` listing
        every candidate instead of silently picking one (#2237).
        """
        name_matches: list[Session] = []
        for s in reversed(self.sessions):
            if s.id == identifier:
                return s
            if s.name == identifier:
                name_matches.append(s)
        if len(name_matches) > 1:
            raise AmbiguousSessionIdentifierError(identifier, name_matches)
        return name_matches[0] if name_matches else None
