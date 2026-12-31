"""The IMPL turn's output document, the cw-stamped sentinel, and blocked results.

cw, never the model, emits the IMPL sentinel (#3061 R4): the turn returns a
strict document holding the framed sentinel and what the turn posted on the
ticket (#4602), the sentinel is parsed with the strict
:class:`~cw.auto_dev_result.AutoDevResult` validation (never the lenient
``parse_stdout``), and every field cw owns is stamped over the model's. The
REVIEW stamper (``stamp_stage_facts``) is not used: its fix-cycle commit
filter would drop the IMPL commit.

The git facts (``branch``, ``fork_point_sha``, ``commits``, ``scope.files``,
``scope.lines_actual``) are cw's measurements of the worktree, taken after the
one cw commit and push; the model's claims about them are overwritten.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from pydantic import ConfigDict, ValidationError

from cw.auto_dev_result import AutoDevResult, Blocker
from cw.auto_dev_result.parse import (
    BLOCKER_REASON_NO_RESULT_EMITTED,
    BLOCKER_REASON_VALIDATION_FAILED,
    extract_block,
)
from cw.auto_dev_result.schema._vocab import (
    EMPTY_DIFF_BLOCKER_REASON,
    EMPTY_DIFF_STATUS,
)
from cw.codex_review import (
    _CODEX_IMPL_BLOCKED_NEXT_ACTIONS,
    STAGE2_IMPL,
    make_codex_blocked,
)
from cw.plan_review._post_report import PostReportFields
from cw.stage_verification.impl_block import (
    IMPL_BLOCKED,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cw.auto_dev_result import PlanSource, ScopeTier
    from cw.branch_git_facts import GitFacts
    from cw.models import TicketTask

#: The git trailer cw puts on its one IMPL commit. The single definition: the
#: codex IMPL addendum receives it through a function-local import in
#: ``cw.contract_manifest._render._stage_addendum``.
IMPL_COMPLETE_TRAILER: Final = "Auto-Dev-Stage: impl-complete"

#: Existing blocker reasons the IMPL stage reuses (none is new to the vocabulary).
IMPL_NOT_PUSHED: Final = "impl_not_pushed"

IMPL_STAGE_COMPLETE: Final = "stage_complete"
IMPL_STATUSES: Final = frozenset({IMPL_STAGE_COMPLETE, IMPL_BLOCKED})

_SENTINEL_OPEN: Final = "<<<AUTO_DEV_RESULT"
_SCHEMA_VERSION: Final = 4


class ImplTurnDocument(PostReportFields):
    """The IMPL turn's ``-o`` document: the framed sentinel and the post report."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    sentinel: str


@dataclass(frozen=True)
class ImplTurn:
    """A parsed turn: the model's sentinel payload and what it reported posting."""

    payload: dict[str, Any]
    report: PostReportFields


@dataclass(frozen=True)
class ImplTurnFailure:
    """Why a turn's output could not become a result (a blocked reason).

    The report is set when the document parsed and only its sentinel did not: the
    comment is on the ticket all the same.
    """

    reason: str
    details: str
    report: PostReportFields = field(default_factory=PostReportFields)


def _sentinel_payload(sentinel: str) -> dict[str, Any] | str:
    """The sentinel's JSON object, or why it is not exactly one valid block."""
    count = sentinel.count(_SENTINEL_OPEN)
    if count != 1:
        return f"expected exactly one framed sentinel block, found {count}"
    block = extract_block(sentinel)
    if block is None:
        return "the sentinel block is not closed"
    try:
        payload = json.loads(block)
    except (json.JSONDecodeError, RecursionError) as exc:
        return f"the sentinel block is not valid JSON: {exc}"
    if not isinstance(payload, dict):
        return "the sentinel block is not a JSON object"
    return payload


def parse_impl_turn(content: str | None) -> ImplTurn | ImplTurnFailure:
    """Parse the ``-o`` *content* strictly into the sentinel payload and post report.

    A missing, empty or invalid document is ``no_result_emitted``; a sentinel
    that is not exactly one framed block, is not JSON, or carries a status
    outside :data:`IMPL_STATUSES` is ``validation_failed``. Schema validation
    happens in :func:`stamp_impl_result`, once cw's facts are in hand.
    """
    if content is None or not content.strip():
        return ImplTurnFailure(
            BLOCKER_REASON_NO_RESULT_EMITTED, "the turn wrote no -o document"
        )
    try:
        document = ImplTurnDocument.model_validate_json(content)
    except ValidationError as exc:
        details = f"the -o document does not match the IMPL turn schema: {exc}"
        return ImplTurnFailure(BLOCKER_REASON_NO_RESULT_EMITTED, details)
    payload = _sentinel_payload(document.sentinel)
    if isinstance(payload, str):
        return ImplTurnFailure(BLOCKER_REASON_VALIDATION_FAILED, payload, document)
    status = payload.get("status")
    if not isinstance(status, str) or status not in IMPL_STATUSES:
        details = f"status {status!r} is not an impl-stage status"
        return ImplTurnFailure(BLOCKER_REASON_VALIDATION_FAILED, details, document)
    return ImplTurn(payload, document)


_REPAIR: Final = "cw repaired the IMPL result: "
_NOTE_CAP: Final = 300


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _stamped_scope(
    payload: dict[str, Any], facts: GitFacts, scope_tier: ScopeTier | None
) -> tuple[dict[str, Any], list[str]]:
    """The stamped ``scope`` and one friction line per model field cw repaired.

    The turn's sentinel is free-form JSON inside the ``-o`` string, so nothing
    constrains its inner fields. A scope object with a non-integer
    ``lines_estimate``, or with no ``forbidden_touched``, used to fail the
    strict validation, and the turn's finished edits were discarded with it.
    cw measures the diff itself, so the estimate is set to the measured lines.
    A missing or null ``forbidden_touched`` asserts nothing and becomes false.
    Any other value there is left to the schema, which reads "true" or 1 as
    touched and refuses what it cannot read: a claim is never overwritten. A
    scope that is not an object is left for validation too.
    """
    measured = {
        "files": facts["files"],
        "lines_actual": facts["lines_actual"],
        "tier": scope_tier,
    }
    scope = payload.get("scope")
    if not isinstance(scope, dict):
        return measured, []
    kept, repairs = dict(scope), []
    if not _is_int(kept.get("lines_estimate")):
        repairs.append(
            f"{_REPAIR}scope.lines_estimate was {kept.get('lines_estimate')!r}"
            f", set to the measured {facts['lines_actual']}"
        )
        kept["lines_estimate"] = facts["lines_actual"]
    if kept.get("forbidden_touched") is None:
        repairs.append(f"{_REPAIR}scope.forbidden_touched was absent, set to false")
        kept["forbidden_touched"] = False
    return {**kept, **measured}, repairs


def _object_ambiguities(payload: dict[str, Any]) -> tuple[object, list[str]]:
    """``ambiguities`` without its prose entries, and those entries as friction.

    IMPL statuses never park on ambiguities, so a string in that list is a note
    the model filed in the wrong field. It is kept, as a friction line, and no
    longer fails the result. A value that is not a list is left for validation.
    """
    ambiguities = payload.get("ambiguities")
    if not isinstance(ambiguities, list):
        return ambiguities, []
    notes = [item for item in ambiguities if isinstance(item, str)]
    kept = [item for item in ambiguities if not isinstance(item, str)]
    return kept, [
        f"{_REPAIR}ambiguities held prose, kept here: {note[:_NOTE_CAP]}"
        for note in notes
    ]


def stamp_impl_result(
    payload: dict[str, Any],
    *,
    task: TicketTask,
    worktree: Path,
    facts: GitFacts,
    scope_tier: ScopeTier | None,
    plan_source: PlanSource,
    extra_friction: Sequence[str],
) -> AutoDevResult:
    """Stamp cw's fields over *payload* and validate it strictly.

    cw-stamped: ``schema_version``, ``ticket_id``, ``stage_reached``,
    ``branch``, ``worktree_path``, ``fork_point_sha``, ``commits`` (every
    ``fork..HEAD`` commit, newest first), ``pr`` and ``pr_created`` (null),
    ``review``, ``scope.files``, ``scope.lines_actual``, ``scope.tier``,
    ``plan_source`` and ``resolution_consumed``. Model-supplied and kept:
    ``status``, ``scope.forbidden_touched`` and ``scope.lines_estimate``,
    ``health``, ``ambiguities``, ``next_actions`` and ``friction_highlights``
    (to which
    *extra_friction* is appended). A model-reported ``blocked`` result gets the
    IMPL label and its blocker moved to ``stage2_impl``.

    Three model slips are repaired instead of failing the result, each with a
    ``friction_highlights`` line: a non-integer ``scope.lines_estimate`` is set
    to the measured lines, a missing or null ``scope.forbidden_touched`` is set
    to false, and string entries in ``ambiguities`` are moved into
    ``friction_highlights`` (capped). A scope that is not an object, a
    ``forbidden_touched`` the schema cannot read as a boolean and a non-list
    ``ambiguities`` still fail. Raises
    ``pydantic.ValidationError`` on a schema or invariant violation.
    """
    scope, scope_repairs = _stamped_scope(payload, facts, scope_tier)
    ambiguities, note_repairs = _object_ambiguities(payload)
    stamped: dict[str, Any] = {
        **payload,
        "schema_version": _SCHEMA_VERSION,
        "ticket_id": task.ticket_id,
        "stage_reached": STAGE2_IMPL,
        "branch": facts["branch"],
        "worktree_path": str(worktree),
        "fork_point_sha": facts["fork_point"] or None,
        "commits": list(facts["commits"]),
        "pr": None,
        "pr_created": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "plan_source": plan_source,
        "scope": scope,
        "resolution_consumed": False,
        "resolution_evidence": None,
    }
    if "ambiguities" in payload:
        stamped["ambiguities"] = ambiguities
    friction = stamped.get("friction_highlights", [])
    if isinstance(friction, list):
        stamped["friction_highlights"] = [
            *friction,
            *extra_friction,
            *scope_repairs,
            *note_repairs,
        ]
    if stamped.get("status") == IMPL_BLOCKED:
        stamped["next_actions"] = list(_CODEX_IMPL_BLOCKED_NEXT_ACTIONS)
        blocker = stamped.get("blocker")
        if isinstance(blocker, dict):
            stamped["blocker"] = {**blocker, "stage": STAGE2_IMPL}
    return AutoDevResult.model_validate(stamped)


def impl_blocked(
    *,
    ticket_id: str,
    worktree: Path,
    reason: str,
    details: str,
    retry_eligible: bool = False,
    measured: tuple[int, int] | None = None,
) -> AutoDevResult:
    """A blocked IMPL result: ``stage2_impl`` and the impl ``next_actions``.

    With *measured* ``(files, lines)``, ``scope.files`` and
    ``scope.lines_actual`` carry cw's measurement of the refused turn's staged
    diff (the schema requires a non-null ``lines_actual`` at ``stage2_impl``).
    """
    result = make_codex_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=reason,
        details=details,
        retry_eligible=retry_eligible,
        stage_reached=STAGE2_IMPL,
    )
    if measured is None:
        return result
    files, lines = measured
    scope = result.scope.model_copy(update={"files": files, "lines_actual": lines})
    return result.model_copy(update={"scope": scope})


def impl_empty_diff_result(
    *,
    ticket_id: str,
    worktree: Path,
    details: str,
    measured: tuple[int, int] | None,
) -> AutoDevResult:
    """The ``empty_diff_blocked`` result: the turn changed nothing against the fork.

    Built on :func:`impl_blocked` with the status swapped and the blocker
    carrying :data:`~cw.auto_dev_result.schema._vocab.EMPTY_DIFF_BLOCKER_REASON`
    and empty ``next_actions`` (a terminal-reject status takes none), then
    re-validated.
    """
    base = impl_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=EMPTY_DIFF_BLOCKER_REASON,
        details=details,
        measured=measured,
    )
    blocker = Blocker(
        stage=STAGE2_IMPL, reason=EMPTY_DIFF_BLOCKER_REASON, details=details
    )
    swapped = base.model_copy(
        update={"status": EMPTY_DIFF_STATUS, "blocker": blocker, "next_actions": []}
    )
    return AutoDevResult.model_validate(swapped.model_dump(mode="json"))


def impl_commit_message(task: TicketTask, *, repair: bool) -> str:
    """cw's one IMPL commit message: subject, a blank line, then the trailer."""
    subject = (
        f"fix: address review feedback for #{task.ticket_id}"
        if repair
        else f"feat: implement #{task.ticket_id}"
    )
    return f"{subject}\n\n{IMPL_COMPLETE_TRAILER}\n"
