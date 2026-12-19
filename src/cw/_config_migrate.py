"""Schema migration helpers for the persisted sessions.json payload.

Pure dict-transform helpers extracted from ``cw.config`` (#1322). These
normalise a raw sessions.json payload into a currently-valid shape without
touching the filesystem — file I/O (read, write) stays in ``cw.config``, and
the one-time legacy backup lives in ``cw._state_backup``, called from
``cw.config.save_state``. Depends only on ``cw.models``/``cw.native_daemon``, never on
``cw.config``, so there is no import cycle.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import TypeAdapter

from cw.models import (
    CW_STATE_SCHEMA_VERSION,
    DEFAULT_LOCAL_LIVENESS_BACKEND,
    Session,
    SessionPurpose,
)
from cw.native_daemon import SHORT_SESSION_ID_RE

logger = logging.getLogger(__name__)


# SessionPurpose values retired by #2130 (RFC 0013 A2), mapped to the nearest
# live purpose. Only these two literals are coerced; any other unknown purpose
# stays a loud ValidationError.
_RETIRED_SESSION_PURPOSES: dict[str, str] = {
    "idea": SessionPurpose.IMPL.value,
    "debt": SessionPurpose.IMPL.value,
}

# Schema version at which surface_ref became hex-only; legacy multiplexer
# surface_refs are cleared only during the upgrade pass from below this version.
_HEX_SURFACE_REF_SCHEMA_VERSION = 5

# Schema version at which local_liveness.start_time_ns switched reference
# points (boot-relative /proc -> epoch-relative psutil.create_time, #921).
# A handle written below this version is in the old format and will never
# compare equal to a freshly-read epoch-relative value for the same live
# process, so it is cleared only during the upgrade pass from below this
# version -- otherwise reconcile would misread a live process (a legacy aider
# handle included) as dead and harvest it out from under an in-flight session.
_EPOCH_LIVENESS_SCHEMA_VERSION = 14
ORIGIN_REMOVAL_VERSION = 22
_TIMING_REMOVAL_VERSION = 23


def _retire_interactive_timing(session_raw: dict[str, Any]) -> None:
    session_raw.pop("backgrounded_at", None)
    session_raw.pop("auto_backgrounded", None)
    # Old writers only stamped surface_bound_at on initial spawn.
    # A subsequent resume replaced that surface under the same id.
    resumed = session_raw.pop("resumed_at", None)
    if resumed is not None:
        session_raw["surface_bound_at"] = resumed


def _retire_session_origin(sessions: list[Any]) -> None:
    """Validate before discarding rows so corrupt files still fail closed."""
    origin_type = TypeAdapter(str)
    for row in sessions:
        if isinstance(row, dict):
            # Missing and unknown string origins historically defaulted to USER.
            origin = origin_type.validate_python(row.get("origin", "user"), strict=True)
            if origin != "daemon":
                Session.model_validate({k: v for k, v in row.items() if k != "origin"})
    before = len(sessions)
    sessions[:] = [
        row
        for row in sessions
        if not isinstance(row, dict) or row.get("origin") == "daemon"
    ]
    if dropped := before - len(sessions):
        logger.warning("State v22 dropped %d legacy USER sessions", dropped)
    for row in sessions:
        if isinstance(row, dict):
            row.pop("origin", None)


def migrate_cw_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalise a raw sessions.json payload into a currently-valid shape.

    The goal is to never brick the tool on a state file that was written by
    an older (or briefly-diverged) version of cw. Unknown or renamed fields
    are coerced; unknown enum values are reset to a safe default with a
    warning rather than raising a validation error.

    The per-session normalisation walk is **version-gated** (#1983): it runs
    only when the on-disk ``schema_version`` is below
    :data:`~cw.models.CW_STATE_SCHEMA_VERSION`. Once a file has round-tripped
    through ``save_state`` at the current version, every field the
    ``_fill_*_default`` helpers inject is already present — Pydantic's own
    model defaults wrote them — so walking N sessions on every ``load_state``
    is pure cost on the hottest read path in cw. ``schema_version`` is still
    stamped unconditionally, outside the loop.
    """
    sessions = raw.get("sessions")
    if "sessions" in raw and not isinstance(sessions, list):
        # Malformed payload — leave schema_version untouched so the
        # corruption surfaces downstream rather than getting a false
        # "fully migrated" stamp.
        return raw
    # Capture the on-disk version before we bump it so per-step guards
    # can condition on "is this an upgrade from version X?".
    on_disk_version = int(raw.get("schema_version") or 0)
    if isinstance(sessions, list) and on_disk_version < CW_STATE_SCHEMA_VERSION:
        for session_raw in sessions:
            if not isinstance(session_raw, dict):
                continue
            if on_disk_version < _TIMING_REMOVAL_VERSION:
                _retire_interactive_timing(session_raw)
            _migrate_zellij_fields(session_raw)
            # Only clear legacy multiplexer surface_refs during the v4→v5
            # upgrade pass.  After migration the field may legally hold any
            # string set by the live daemon path; re-clearing it on every
            # load would wipe valid programmatic writes (e.g. test fixtures,
            # daemon-spawn short ids that happen to look like plain strings).
            if on_disk_version < _HEX_SURFACE_REF_SCHEMA_VERSION:
                _clear_non_hex_surface_refs(session_raw)
            if on_disk_version < _EPOCH_LIVENESS_SCHEMA_VERSION:
                _clear_stale_local_liveness(session_raw)
            coerce_session_purpose(session_raw)
            _fill_linkage_field_defaults(session_raw)
            _fill_last_result_default(session_raw)
            _fill_cost_fields_default(session_raw)
            _fill_session_lane_default(session_raw)
            _fill_session_stage_default(session_raw)
            _fill_session_consecutive_salvage_skips_default(session_raw)
            _fill_session_liveness_bucket_default(session_raw)
            _fill_session_consecutive_park_vetoes_default(session_raw)
            _fill_session_last_result_source_default(session_raw)
            _fill_session_consecutive_sentinel_mismatch_vetoes_default(session_raw)
            _fill_session_liveness_attention_next_eligible_at_default(session_raw)
            _fill_session_local_liveness_backend_default(session_raw)
            _fill_session_usage_default(session_raw)
        if on_disk_version < ORIGIN_REMOVAL_VERSION:
            _retire_session_origin(sessions)
    # Bump persisted schema_version to current after all migration steps.
    raw["schema_version"] = CW_STATE_SCHEMA_VERSION
    return raw


def _migrate_zellij_fields(session_raw: dict[str, Any]) -> None:
    """Rename the pre-0.4 zellij_pane field and drop zellij_tab.

    Migration armor — do not delete. Users in the wild still have
    `sessions.json` files from the Zellij era. Since #1983 the rename runs
    only on the upgrade pass (on-disk schema_version below
    CW_STATE_SCHEMA_VERSION), not on every load: a Zellij-era file is by
    definition below the current version, so it is still caught the first
    time this version of cw reads it, and the resulting ``save_state`` stamps
    it current so the walk never repeats.
    """
    if "zellij_pane" in session_raw and "surface_ref" not in session_raw:
        session_raw["surface_ref"] = session_raw.pop("zellij_pane")
    else:
        session_raw.pop("zellij_pane", None)
    session_raw.pop("zellij_tab", None)


def coerce_session_purpose(session_raw: dict[str, Any]) -> None:
    """Map a retired ``purpose`` (``idea``/``debt``) to ``impl`` with a warning.

    Shared by the sessions.json migrator (schema v21) and the archive read in
    ``cw.session_retention.find_session_by_id``, which parses archive lines
    without running the migrator. A hard failure would brick ``load_state``
    for operators with ``cw start``-era sessions.
    """
    purpose = session_raw.get("purpose")
    if isinstance(purpose, str) and purpose in _RETIRED_SESSION_PURPOSES:
        replacement = _RETIRED_SESSION_PURPOSES[purpose]
        logger.warning(
            "session %s has retired purpose %r; coercing to %r",
            session_raw.get("id", "<unknown>"),
            purpose,
            replacement,
        )
        session_raw["purpose"] = replacement


def _fill_linkage_field_defaults(session_raw: dict[str, Any]) -> None:
    """Fill parent_session_id and worker_session_ids introduced in schema v2.

    Runs unconditionally and is idempotent: if the fields are already present
    they are left untouched, so a v2 file round-trips without modification.
    The canonical source of truth for these defaults is the Session Pydantic
    model; this helper exists only to ensure the on-disk file gets the keys
    explicitly so re-saves don't lose them.
    """
    if "parent_session_id" not in session_raw:
        session_raw["parent_session_id"] = None
    if "worker_session_ids" not in session_raw:
        session_raw["worker_session_ids"] = []


def _fill_last_result_default(session_raw: dict[str, Any]) -> None:
    """Fill last_result introduced in schema v3.

    Idempotent like the linkage defaults helper. Sessions that pre-date the
    headless auto-dev parser have no last_result on disk; setting None
    explicitly keeps the on-disk shape stable across re-saves.
    """
    if "last_result" not in session_raw:
        session_raw["last_result"] = None


def _fill_cost_fields_default(session_raw: dict[str, Any]) -> None:
    """Fill cost_usd and cost_breakdown introduced in schema v4.

    Idempotent: existing values are preserved.
    """
    if "cost_usd" not in session_raw:
        session_raw["cost_usd"] = None
    if "cost_breakdown" not in session_raw:
        session_raw["cost_breakdown"] = None


def _fill_session_lane_default(session_raw: dict[str, Any]) -> None:
    """Fill Session.lane introduced in schema v9 (GitHub #594). Idempotent."""
    if "lane" not in session_raw:
        session_raw["lane"] = None


def _fill_session_stage_default(session_raw: dict[str, Any]) -> None:
    """Fill Session.stage introduced in schema v10 (GitHub #612). Idempotent."""
    if "stage" not in session_raw:
        session_raw["stage"] = None


def _fill_session_consecutive_salvage_skips_default(
    session_raw: dict[str, Any],
) -> None:
    """Fill Session.consecutive_salvage_skips introduced in schema v12 (#974).

    Idempotent.
    """
    if "consecutive_salvage_skips" not in session_raw:
        session_raw["consecutive_salvage_skips"] = 0


def _fill_session_liveness_bucket_default(session_raw: dict[str, Any]) -> None:
    """Fill Session.liveness_bucket introduced in schema v13 (GitHub #1001).

    Idempotent.
    """
    if "liveness_bucket" not in session_raw:
        session_raw["liveness_bucket"] = "live"


def _fill_session_consecutive_park_vetoes_default(
    session_raw: dict[str, Any],
) -> None:
    """Fill Session.consecutive_park_vetoes introduced in schema v15 (#1445).

    Idempotent.
    """
    if "consecutive_park_vetoes" not in session_raw:
        session_raw["consecutive_park_vetoes"] = 0


def _fill_session_last_result_source_default(session_raw: dict[str, Any]) -> None:
    """Fill Session.last_result_source introduced in schema v16 (#1456).

    Idempotent.
    """
    if "last_result_source" not in session_raw:
        session_raw["last_result_source"] = None


def _fill_session_consecutive_sentinel_mismatch_vetoes_default(
    session_raw: dict[str, Any],
) -> None:
    """Fill Session.consecutive_sentinel_mismatch_vetoes (schema v17, #1449).

    Idempotent.
    """
    if "consecutive_sentinel_mismatch_vetoes" not in session_raw:
        session_raw["consecutive_sentinel_mismatch_vetoes"] = 0


def _fill_session_liveness_attention_next_eligible_at_default(
    session_raw: dict[str, Any],
) -> None:
    """Fill Session.liveness_attention_next_eligible_at (schema v18, #1858).

    Idempotent.
    """
    if "liveness_attention_next_eligible_at" not in session_raw:
        session_raw["liveness_attention_next_eligible_at"] = None


def _fill_session_local_liveness_backend_default(session_raw: dict[str, Any]) -> None:
    """Fill LocalLivenessHandle.backend (schema v19, #2369).

    ``"aider"`` (a legacy persisted value; the aider executor was removed in
    #3995) matches the model default but, for a handle that predates the
    field, it is a placeholder, not evidence. The raw payload cannot say which
    executor launched the process and, once saved, the value is
    indistinguishable from a genuine legacy aider handle, so this pass does not
    decide:
    ``cw.reconcile.harvest_synthesis._resolve_harvest_backend`` verifies it at harvest
    against the worktree's launch logs and the session's spawn stage (#2512).
    A None handle is left untouched. Idempotent.
    """
    handle = session_raw.get("local_liveness")
    if isinstance(handle, dict) and "backend" not in handle:
        logger.warning(
            "session %s: local_liveness.backend missing during v18->v19 "
            "migration; recorded as 'aider' (unproven for a handle that "
            "predates the field; verified at harvest, GitHub #2369, #2512)",
            session_raw.get("id", "<unknown>"),
        )
        handle["backend"] = DEFAULT_LOCAL_LIVENESS_BACKEND


def _fill_session_usage_default(session_raw: dict[str, Any]) -> None:
    """Fill Session.usage introduced in schema v20 (#3063, RFC 0018 C4).

    ``None`` means "never accounted", which is exactly what a pre-v20 session
    is. Idempotent: an existing value is preserved.
    """
    if "usage" not in session_raw:
        session_raw["usage"] = None


def _clear_non_hex_surface_refs(session_raw: dict[str, Any]) -> None:
    """Clear non-native surface_ref values (legacy cmux/tmux pane IDs).

    Native daemon workers store an 8-char hex short-id as surface_ref.
    Legacy cmux/tmux backends stored pane references like "ws:0.1" or
    "tmux-pane-3". Clear any value that doesn't match the native hex
    pattern so stale references don't confuse reconcile.
    """
    surface_ref = session_raw.get("surface_ref")
    if surface_ref is None:
        return
    if not SHORT_SESSION_ID_RE.fullmatch(surface_ref):
        session_raw["surface_ref"] = None


def _clear_stale_local_liveness(session_raw: dict[str, Any]) -> None:
    """Clear a pre-v14 local_liveness handle (boot-relative start_time_ns).

    A handle captured before the #921 psutil switch stores start_time_ns in
    the old boot-relative /proc format, which will never equal a freshly-read
    epoch-relative value for the same still-live process -- so leaving it in
    place would cause reconcile to misclassify a live session as dead
    on the first pass after upgrade. Clearing it drops the fast process-exit
    harvest path for that session; only a freshly captured epoch-relative
    handle restores it. (There is no wall-clock fallback sweep anymore —
    the process-kill timeouts were removed — so until then, such a
    session surfaces only through the signal-only liveness sweep.)
    """
    if session_raw.get("local_liveness") is not None:
        logger.info(
            "session %s: clearing pre-v%d local_liveness handle "
            "(boot-relative start_time_ns incompatible with epoch-relative "
            "format, GitHub #921)",
            session_raw.get("id", "<unknown>"),
            _EPOCH_LIVENESS_SCHEMA_VERSION,
        )
        session_raw["local_liveness"] = None
