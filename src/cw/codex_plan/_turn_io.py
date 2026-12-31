"""What a codex PLAN turn leaves behind, and what cw does with it (#4601).

A PLAN turn edits ``.cw/plan-draft.md`` in place, writes the questions file and
posts its own ticket comment. This module holds cw's side of that:

- :func:`draft_turn` keeps the pre-turn draft, in memory and under the state
  directory, and puts it back unless the turn's edit was accepted.
- :func:`adopt_draft` takes the edited file over: cw's leading block, no sign-off
  markers, the pre-turn draft as the backup.
- :func:`reconcile_questions` checks the questions file against the sentinel.
- :func:`complete_approved_draft` reads a request for an approval the row already
  holds as completion.
- :class:`TurnLog` collects what every turn of the dispatch reported posting, and
  :meth:`TurnLog.stamp` puts it on the one result.
- :func:`post_turn_state` reads the ticket again after the turn, so an answer the
  turn read is one cw can check its settlement claims against.

:class:`TrackerState` lives here, not beside the resume gate, because the round
reads it on both sides of the turn.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from pydantic import ValidationError

from cw.atomic import atomic_write_bytes
from cw.auto_dev_result import SCOPE_GATED_APPROVAL_STATUSES, AutoDevResult
from cw.auto_dev_result.schema._validators import (
    normalize_post_failure_reason,
    normalize_posted_comment_ids,
)
from cw.codex_plan._decisions import readable_ledger, stale_hardening_friction
from cw.codex_plan._draft_store import (
    clear_pre_turn_draft,
    put_back,
    save_pre_turn_draft,
)
from cw.codex_plan._result import (
    PLAN_AMBIGUITIES_PENDING,
    PLAN_PREMISES_PENDING,
    clean_plan_text,
    draft_body,
    write_plan_draft,
)
from cw.codex_plan._settle import effective_park_state, park_state
from cw.codex_plan._tracker import (
    discover_resolutions_source,
    keeping_bound,
    observe_tracker,
)
from cw.exceptions import CwError
from cw.plan_fingerprint import (
    PLAN_DRAFT_FINGERPRINT_KEY,
    PLAN_DRAFT_RELATIVE_PATH,
)
from cw.plan_questions import (
    PLAN_QUESTIONS_RELATIVE_PATH,
    PlanQuestions,
    PlanQuestionsError,
    questions_mismatch,
    read_plan_questions,
)
from cw.plan_review import RESOLVE_NEXT_ACTION
from cw.plan_review._post_report import expected_post_failure
from cw.posted_comments import claim_hold, claimed_ids, reported_claims
from cw.stage_verification.plan_gates import (
    CODEX_PLAN_GATE_FAILED,
    PLAN_PENDING_APPROVAL,
    PLAN_STAGE_COMPLETE,
    GateFailure,
)
from cw.ticket_snapshot import context_for_client, record_snapshot_from_github
from cw.ticket_snapshot._pending import ingest_pending

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence
    from datetime import datetime
    from pathlib import Path

    from cw.codex_plan._run import _McpTarget, _Round, _Run
    from cw.codex_plan._settle import ParkState
    from cw.codex_plan._tracker import ResolutionsSource, TrackerObservation
    from cw.models import TicketTask
    from cw.plan_fingerprint import LeadingBlock
    from cw.ticket_snapshot import SnapshotContext, TicketSnapshot

_log = logging.getLogger(__name__)

#: The ``.cw/`` artifacts a PLAN turn is told to write; the read-only guard
#: leaves these two out of its artifact check.
PLAN_AUTHORED_PATHS: Final = frozenset(
    {PLAN_DRAFT_RELATIVE_PATH.as_posix(), PLAN_QUESTIONS_RELATIVE_PATH.as_posix()}
)
DRAFT_NOT_PERSISTED_PREFIX: Final = "plan pre-turn draft not persisted: "
SNAPSHOT_NOT_REFRESHED: Final = (
    "plan ticket snapshot not refreshed: settlements and source parks used the "
    "stored snapshot"
)
QUESTIONS_MISMATCH_PREFIX: Final = "plan questions mismatch: "
APPROVAL_WITH_QUESTIONS_PREFIX: Final = "plan approval status read as "
DRAFT_NOT_RESTORED_PREFIX: Final = "plan pre-turn draft not restored: "
_VERIFY_NEXT_ACTION: Final = "user_verify_premises"
APPROVED_DRAFT_COMPLETED: Final = (
    "plan approval status read as stage_complete: the resumed draft is approved"
)


@dataclass
class TurnLog:
    """What the dispatch's turns reported posting, and cw's notes about them."""

    ids: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    friction: list[str] = field(default_factory=list)
    #: The last restore of a pre-turn draft failed: what is on disk was rejected.
    unrestored: bool = False

    def add(self, ids: Sequence[str], *failures: str | None) -> None:
        """Record one turn's post report."""
        self.ids.extend(ids)
        self.failures.extend(failure for failure in failures if failure)

    def report(
        self, ids: Sequence[str], failure: str | None, *, label: str, expected: bool
    ) -> None:
        """Record a plan turn's report; an *expected* post it is silent on failed."""
        if expected:
            failure = expected_post_failure(ids, failure, label=label)
        self.add(ids, failure)

    def note(self, token: str) -> None:
        """Record one friction token for the result."""
        self.friction.append(token)

    def stamp(self, result: AutoDevResult) -> AutoDevResult:
        """*result* with every turn's report merged after its own."""
        ids = dict.fromkeys(
            normalize_posted_comment_ids([*result.posted_comment_ids, *self.ids])
        )
        reasons = [result.post_failure_reason, *self.failures]
        failures = dict.fromkeys(
            reason for reason in map(normalize_post_failure_reason, reasons) if reason
        )
        update: dict[str, object] = {
            "posted_comment_ids": list(ids),
            "post_failure_reason": "; ".join(failures) or None,
            "friction_highlights": [*result.friction_highlights, *self.friction],
        }
        if self.unrestored:
            update[PLAN_DRAFT_FINGERPRINT_KEY] = None
        return result.model_copy(update=update)


@dataclass
class DraftTurn:
    """One open turn's pre-turn draft. *owned*: this turn wrote the stored record."""

    path: Path
    client: str
    ticket_id: str
    before: bytes | None
    log: TurnLog
    owned: bool = False
    kept: bool = False
    failed: bool = False

    def keep(self) -> None:
        """Accept the turn's draft; nothing puts the old one back after this."""
        self.kept = True
        self._clear()

    def restore(self) -> bool:
        """Put the pre-turn draft back, or remove the file when there was none.

        ``False`` when the draft could not be written: the failure goes on the
        result and the record stays, so the next dispatch restores it.
        """
        try:
            put_back(self.path, self.before)
        except OSError as exc:
            _log.warning(
                "plan draft: pre-turn draft not restored client=%s ticket_id=%s",
                self.client,
                self.ticket_id,
                exc_info=True,
            )
            self.log.note(f"{DRAFT_NOT_RESTORED_PREFIX}{type(exc).__name__}")
            self.log.unrestored = self.failed = True
            return False
        self.log.unrestored = self.failed = False
        return True

    def holds(self, body: str) -> bool:
        """Whether *body* is the pre-turn draft's body, cw's own lines aside."""
        text = _decoded(self.before)
        return text is not None and body == draft_body(text)

    def close(self) -> None:
        """End the turn: restore unless accepted, and only then drop the record."""
        if self.kept or self.failed:
            return
        if self.restore():
            self._clear()

    def _clear(self) -> None:
        if self.owned:
            clear_pre_turn_draft(client=self.client, ticket_id=self.ticket_id)
            self.owned = False


@contextmanager
def draft_turn(
    worktree: Path, *, client: str, ticket_id: str, log: TurnLog
) -> Iterator[DraftTurn]:
    """Hold the current draft while a turn edits it; restored unless kept.

    The stored record protects against a killed driver. It is not a gate: when it
    cannot be written the turn still runs, with a friction token. A nested turn
    leaves the outer turn's record alone.
    """
    path = worktree / PLAN_DRAFT_RELATIVE_PATH
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        before = None
    turn = DraftTurn(
        path=path, client=client, ticket_id=ticket_id, before=before, log=log
    )
    try:
        turn.owned = save_pre_turn_draft(
            client=client, ticket_id=ticket_id, worktree=worktree, content=before
        )
    except (CwError, OSError) as exc:
        log.note(f"{DRAFT_NOT_PERSISTED_PREFIX}{type(exc).__name__}")
    try:
        yield turn
    finally:
        turn.close()


def _decoded(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def adopt_draft(
    worktree: Path, turn: DraftTurn, *, book: LeadingBlock, require_change: bool
) -> str | None:
    """Take over the draft *turn* wrote; its cleaned body, or ``None`` for no plan.

    ``None``: the file is missing, unreadable or holds nothing but cw's own lines,
    or *require_change* and its body is still the pre-turn one. The file is
    rewritten under *book*'s leading block, with the pre-turn draft as the backup.

    Raises ``OSError`` when that rewrite fails.
    """
    try:
        text = _decoded((worktree / PLAN_DRAFT_RELATIVE_PATH).read_bytes())
    except OSError:
        return None
    if text is None or not clean_plan_text(text).strip():
        return None
    body = draft_body(text)
    if require_change and turn.holds(body):
        return None
    # Rewound without a backup, so the one write_plan_draft takes is of the
    # pre-turn draft: the turn's own text goes straight back.
    if turn.before is None or not turn.before.strip():
        # write_plan_draft refuses to replace an empty draft.
        turn.path.unlink(missing_ok=True)
    else:
        atomic_write_bytes(turn.path, turn.before)
    write_plan_draft(worktree, text, book=book)
    return body


def _questions_failure(why: str) -> GateFailure:
    return GateFailure(CODEX_PLAN_GATE_FAILED, f"gate plan_questions: {why}")


def _pending_park(questions: PlanQuestions) -> tuple[str, list[str]]:
    """The pending status and next actions *questions*' open items call for."""
    if not questions.premises:
        return PLAN_AMBIGUITIES_PENDING, [RESOLVE_NEXT_ACTION]
    also = [RESOLVE_NEXT_ACTION] if questions.ambiguities else []
    return PLAN_PREMISES_PENDING, [_VERIFY_NEXT_ACTION, *also]


def _listed_updates(
    questions: PlanQuestions, result: AutoDevResult
) -> tuple[dict[str, object], list[str]]:
    """What the questions file changes on *result*, and the tokens that say so."""
    updates: dict[str, object] = {}
    tokens: list[str] = []
    differing = questions_mismatch(
        questions, ambiguities=result.ambiguities, premises=result.premises
    )
    if differing is not None:
        updates.update(ambiguities=questions.ambiguities, premises=questions.premises)
        tokens.append(
            f"{QUESTIONS_MISMATCH_PREFIX}{differing} taken from "
            f"{PLAN_QUESTIONS_RELATIVE_PATH}"
        )
    asked = questions.ambiguities or questions.premises
    if asked and result.status in SCOPE_GATED_APPROVAL_STATUSES:
        status, actions = _pending_park(questions)
        updates.update(status=status, next_actions=actions)
        tokens.append(
            f"{APPROVAL_WITH_QUESTIONS_PREFIX}{status}: "
            f"{PLAN_QUESTIONS_RELATIVE_PATH} lists open items"
        )
    return updates, tokens


def reconcile_questions(
    worktree: Path, result: AutoDevResult
) -> AutoDevResult | GateFailure:
    """*result* with the questions the turn's comment was numbered from.

    The posted text comes from the questions file, so on a mismatch the file's
    lists replace the sentinel's and a friction token says so. A request for
    approval beside a listed question becomes the park on that question: dispatch
    can advance an approval with no answer. A file that cannot be used, a pending
    status it leaves without an item, and a ``stage_complete`` beside any listed
    question (the sentinel's own repeat of it included) are each a refused gate.
    """
    try:
        questions = read_plan_questions(worktree)
    except PlanQuestionsError as exc:
        return _questions_failure(f"{exc}")
    asked = questions.ambiguities or questions.premises
    if result.status == PLAN_STAGE_COMPLETE and asked:
        return _questions_failure(
            f"{PLAN_QUESTIONS_RELATIVE_PATH} lists questions beside a "
            "stage_complete sentinel"
        )
    updates, tokens = _listed_updates(questions, result)
    if not updates:
        return result
    payload = result.model_dump(mode="json")
    payload.update(updates, friction_highlights=[*result.friction_highlights, *tokens])
    try:
        return AutoDevResult.model_validate(payload)
    except ValidationError as exc:
        return _questions_failure(
            f"the lists of {PLAN_QUESTIONS_RELATIVE_PATH} do not fit status "
            f"{result.status}: {exc.errors()[0]['msg']}"
        )


def complete_approved_draft(result: AutoDevResult) -> AutoDevResult:
    """A request for approval over an approved draft, read as ``stage_complete``.

    Off GitHub a turn runs even when the row approves the draft it resumed. With
    no open item, its ``plan_pending_approval`` asks for what the row already
    grants. The approval check that follows still compares fingerprints, so a
    Large draft the turn changed parks again.
    """
    if result.status != PLAN_PENDING_APPROVAL or result.ambiguities or result.premises:
        return result
    friction = [*result.friction_highlights, APPROVED_DRAFT_COMPLETED]
    return result.model_copy(
        update={
            "status": PLAN_STAGE_COMPLETE,
            "next_actions": [],
            "friction_highlights": friction,
        }
    )


@dataclass(frozen=True)
class TrackerState:
    """What the round read from the tracker and the row."""

    observation: TrackerObservation
    source: ResolutionsSource
    park: ParkState


def tracker_state(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    task: TicketTask,
    *,
    reported_ids: Sequence[str] = (),
    bound_before: Collection[str] = (),
) -> TrackerState:
    """The round's reading of *snapshot* and *task*'s row resolutions.

    *reported_ids* are the comments this run's own turns say they posted, which
    no row carries yet: they are claimed like the row's, except that none of
    them takes away a resolutions comment in *bound_before*.
    """
    reported, holds = reported_claims(reported_ids)
    observation = observe_tracker(
        snapshot,
        ctx,
        claimed_ids=claimed_ids(task) | reported,
        claim_hold=claim_hold(task) or holds,
    )
    if reported:
        unreported = observe_tracker(
            snapshot, ctx, claimed_ids=claimed_ids(task), claim_hold=claim_hold(task)
        )
        observation = keeping_bound(observation, unreported, bound_before)
    source = discover_resolutions_source(task.operator_resolutions, observation)
    stale = stale_hardening_friction(task, observation)
    return TrackerState(
        observation=observation,
        source=replace(source, friction=(*source.friction, *stale)),
        park=park_state(snapshot),
    )


def record_ticket_snapshot(
    ticket_id: str, client_name: str, cwd: Path
) -> TicketSnapshot | None:
    """Fetch and record this run's GitHub snapshot; ``None`` on failure.

    A failure is not fatal by itself: the run goes on without the ticket's
    resolutions, and parks when the ticket carries their marker (#4653).

    The returned snapshot is the one the resume gate reads (#3464): never the
    row's stored snapshot, which has no freshness check and after a failed
    fetch would be the previous round's. Sources for the log are the row
    (``task.ticket_id``, ``task.client``).
    """
    try:
        return record_snapshot_from_github(ticket_id, client_name, cwd).snapshot
    except (CwError, OSError):
        _log.warning(
            "codex plan: ticket snapshot not recorded ticket_id=%s client=%s",
            ticket_id,
            client_name,
            exc_info=True,
        )
        return None


def snapshot_context(run: _Run, target: _McpTarget) -> SnapshotContext:
    """The trust inputs of *run*'s ticket reads."""
    ctx = context_for_client(run.client, run.worktree, resolve_login=False)
    # The binding-first target reads the ticket from GitHub (an unset tracker
    # included), so its live snapshot binds by the GitHub rules.
    return replace(ctx, github=True) if target.github else ctx


def tracker_snapshot(
    run: _Run, target: _McpTarget, ctx: SnapshotContext
) -> TicketSnapshot | None:
    """This run's live GitHub snapshot, or the row's stored one elsewhere.

    On GitHub the stored snapshot is never read: a failed live fetch is the
    unobserved shape, not the previous round's snapshot.
    """
    if target.github:
        return record_ticket_snapshot(
            run.task.ticket_id, run.task.client, run.client.workspace_path
        )
    return ctx.resolve(run.task, "plan")


def post_turn_state(
    run: _Run, round_: _Round, posted_ids: Collection[str], launched_at: datetime
) -> TrackerState:
    """The ticket as it is after the turn, for the turn's settlement claims.

    The park the turn answered is the one from before it, never the one it has
    just posted: on GitHub the pre-turn park stands; elsewhere this turn's own
    posts (*posted_ids*, and anything from *launched_at* on) are left out. With no
    snapshot to read, the pre-turn state stands.
    """
    ingest_pending(
        run.worktree,
        client=run.client,
        ticket_id=run.task.ticket_id,
        allow_fetch=False,
    )
    ctx = snapshot_context(run, round_.target)
    snapshot = tracker_snapshot(run, round_.target, ctx)
    if not round_.target.github and (
        snapshot is None or snapshot.fetched_at < launched_at.replace(microsecond=0)
    ):
        run.posts.note(SNAPSHOT_NOT_REFRESHED)
    if snapshot is None:
        return round_.state
    state = tracker_state(
        snapshot,
        ctx,
        run.task,
        reported_ids=run.posts.ids,
        bound_before=round_.state.observation.granting_marker_comment_ids(),
    )
    if round_.target.github:
        return replace(state, park=round_.state.park)
    park = effective_park_state(
        snapshot,
        readable_ledger(run),
        exclude_ids=posted_ids,
        posted_before=launched_at,
    )
    return replace(state, park=park)


__all__ = [
    "APPROVAL_WITH_QUESTIONS_PREFIX",
    "APPROVED_DRAFT_COMPLETED",
    "DRAFT_NOT_PERSISTED_PREFIX",
    "DRAFT_NOT_RESTORED_PREFIX",
    "PLAN_AUTHORED_PATHS",
    "QUESTIONS_MISMATCH_PREFIX",
    "SNAPSHOT_NOT_REFRESHED",
    "DraftTurn",
    "TrackerState",
    "TurnLog",
    "adopt_draft",
    "complete_approved_draft",
    "draft_turn",
    "post_turn_state",
    "reconcile_questions",
    "record_ticket_snapshot",
    "snapshot_context",
    "tracker_snapshot",
    "tracker_state",
]
