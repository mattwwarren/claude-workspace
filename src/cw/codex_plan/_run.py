"""The codex PLAN stage, end to end (#3060, RFC 0018 C1).

:func:`run_plan_stage_and_complete` is what ``cw codex run --stage plan``
runs. Everything happens inside :func:`cw.codex_stage_completion.run_guarded_stage`,
so a stage fault completes the session as ``unexpected_error`` at
``stage1_plan`` and returns the claimed row to PENDING. The ordered flow:

1. Resolve the tracker. A non-GitHub tracker must have a usable codex MCP
   server (the run-time backstop of the pre-dispatch gate), or the run blocks
   ``tracker_mcp_unavailable_pre_dispatch``.
2. Read the tracker state (this run's live GitHub snapshot, or the row's
   stored snapshot elsewhere) and a resumable draft. A resumed draft goes
   through the resume gate (:mod:`cw.codex_plan._resume`): the resolutions
   delta and its revision, then the approved-fingerprint fast path, which
   runs no turn at all. Off GitHub the stored snapshot may be stale, so the turn
   always runs: an approved draft completes after it, and a park over the
   resolutions source waits for it (#4601).
3. Otherwise resolve cw's command-doc tree and render the prompt (any
   failure blocks ``plan_missing_context``), then launch one ``codex exec``
   turn with no timeout (ADR-0014). The turn reads the ticket, writes
   ``.cw/plan-draft.md`` and ``.cw/plan-questions.json`` and posts its own
   comment (#4601); the read-only guard refuses any other change.
4. Parse the ``-o`` document strictly, stamp the sentinel, and take over the
   two files (:mod:`cw.codex_plan._turn_io`). A turn cw rejects has its draft
   put back; a comment it posted stays on the ticket.
5. cw reads the ticket again, validates the turn's settlement claims, settles
   the tracker fingerprint, checks the deferred stubs and runs the round
   counter and cap.
6. Gate set B, then the two review stations (binding on a completing exit,
   advisory on a park), then the artifacts and the fingerprint binding.
7. Record plan decisions, put every turn's post report on the result, complete
   through the door and emit ``session.completed``. cw posts nothing.

Every ``blocked`` result goes through :meth:`_Run.blocked`, which emits one
``stage.errored`` event. The three stage events are driver-emitted, never
model-emitted.
"""

from __future__ import annotations

import functools
import json
import shutil
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    AGENT_BLOCK_BLOCKER_REASON,
    AMBIGUITY_SCAN_UNCONVERGED_BLOCKER_REASON,
    DEFERRED_STUB_UNRESOLVED_BLOCKER_REASON,
    PLAN_MISSING_CONTEXT_BLOCKER_REASON,
)
from cw.backend_mcp_config import McpState, read_backend_mcp
from cw.bindings_block import bindings_block_for, effective_tickets_system
from cw.codex_plan._argv import require_plan_approval_argv
from cw.codex_plan._decisions import (
    RoundPark,
    note_answered_decisions,
    readable_ledger,
    standing_park,
)
from cw.codex_plan._draft_store import (
    pre_turn_draft_path,
    restore_interrupted_draft,
)
from cw.codex_plan._exits import (
    _complete,
    _consolidated_block,
    _Exit,
    _gate,
    _park,
    _with_friction,
)
from cw.codex_plan._preflight import origin_sync_block
from cw.codex_plan._prompt import (
    PLAN_TURN_SCHEMA,
    ResumeFacts,
    TicketText,
    command_docs_root,
    prefetch_ticket,
    render_plan_prompt,
)
from cw.codex_plan._reemit import ReemitBudget, repair_gate_set_b
from cw.codex_plan._result import (
    OWN_EXIT_STATUSES,
    PARK_STATUSES,
    PLAN_BLOCKED,
    PLAN_NO_OP,
    RESUME_FRICTION,
    STAGE_PLAN_GENERATED,
    STAGE_SCAN_SKIPPED,
    PlanTurnFailure,
    clean_plan_text,
    on_disk_leading_block,
    parse_plan_turn,
    plan_blocked,
    read_resume_draft,
    stamp_turn_blocked,
)
from cw.codex_plan._resume import (
    APPROVED_FINGERPRINT_MATCH,
    EXIT_STATUSES,
    GateOutcome,
    RoundBook,
    cap_check,
    fast_path_reason,
    resume_gate,
    settle_fingerprint,
    source_park,
    synthesize_fast_path_result,
    unconverged_details,
)
from cw.codex_plan._rounds import review_rounds
from cw.codex_plan._settle import (
    SettleOutcome,
    effective_park_state,
    settlement_sources,
    unresolved_stubs,
    validate_settlements,
)
from cw.codex_plan._tracker import hardening_text, resolutions_section_text
from cw.codex_plan._turn_io import (
    PLAN_AUTHORED_PATHS,
    TrackerState,
    TurnLog,
    adopt_draft,
    complete_approved_draft,
    draft_turn,
    post_turn_state,
    reconcile_questions,
    snapshot_context,
    tracker_snapshot,
    tracker_state,
)
from cw.codex_review import (
    STAGE1_PLAN,
    _classify_turn_failure,
    _codex_scratch_dir,
)
from cw.codex_review_signals import record_event_best_effort
from cw.codex_runner import build_codex_exec_argv
from cw.codex_stage_completion import (
    complete_session_through_door,
    flush_late_usage,
    run_guarded_stage,
    with_usage_friction,
)
from cw.codex_usage import NO_USAGE, UsageAccumulator
from cw.contract_manifest import RenderError
from cw.dev_queue import _PRE_DISPATCH_TRACKER_MCP_REASON
from cw.models import CODEX_BACKEND, OrchestratorEventType, Stage
from cw.models.bindings import Harness, TicketsBinding
from cw.models.enums import StageIdentifier
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_questions import clear_plan_questions
from cw.posted_comments import claim_hold, claimed_ids
from cw.read_only_guard import PLAN_ROLE, ReadOnlyTurnRefusedError, TurnOwner
from cw.stage_verification.plan_gates import (
    CODEX_PLAN_ARTIFACT_MISSING,
    ApprovalCheck,
    GateFailure,
    check_large_tier_approval,
)
from cw.ticket_snapshot import SnapshotRefusedError
from cw.tolerated_paths import tolerated_paths
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker
from cw.tracker_io import TrackerIoConfigError
from cw.tracker_io._argv import validate_server_name

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._result import PlanTurn, ResumeDraft
    from cw.codex_plan._tracker import TrackerObservation
    from cw.codex_plan._turn_io import DraftTurn
    from cw.codex_runner import CodexRunner, CodexRunResult
    from cw.models import ClientConfig, TicketTask
    from cw.plan_fingerprint import LeadingBlock
    from cw.plan_ledger import PlanLedger
    from cw.plan_review import PlanSettlement

#: The intake stage identifier (the ``prev_stage`` of the generated event).
STAGE_INTAKE: Final = StageIdentifier.S0_INTAKE.value

_SCHEMA_NAME: Final = "plan-schema.json"
_OUTPUT_NAME: Final = "plan-output.json"


@dataclass(frozen=True)
class _McpTarget:
    """The turn's tracker read path: GitHub, or one MCP server."""

    server: str | None = None

    @property
    def github(self) -> bool:
        return self.server is None


@dataclass(frozen=True)
class _Run:
    """Everything one PLAN run needs; methods are the flow's steps."""

    runner: CodexRunner
    task: TicketTask
    client: ClientConfig
    worktree: Path
    sid: str
    sess_name: str
    model: str | None
    reasoning_effort: str | None
    usage: UsageAccumulator = NO_USAGE
    book: RoundBook = field(default_factory=RoundBook)
    reemit: ReemitBudget = field(default_factory=ReemitBudget)
    #: Findings-ledger friction tokens (#4245); shared by every copy of the
    #: run, so a token survives ``run = gate.run``.
    ledger_friction: list[str] = field(default_factory=list)
    #: Decision ids an attributed settlement answered in this dispatch
    #: (#4256); shared by every copy of the run, like ``ledger_friction``.
    answered_decisions: set[str] = field(default_factory=set)
    #: What the turns reported posting (#4601); shared by every copy of the run.
    posts: TurnLog = field(default_factory=TurnLog)
    #: The ticket's own binding resolutions (its body section or one comment),
    #: verbatim; empty when none binds. Set once the tracker is read (#4653).
    hardening: str = ""
    #: This GitHub run could not record the ticket snapshot (#4653).
    snapshot_missing: bool = False
    #: The resolved read target is GitHub, so the stations may post there
    #: directly (#4601). Set with the other facts of the tracker read.
    posts_to_github: bool = True

    # -- events -------------------------------------------------------------

    def emit(
        self,
        event_type: OrchestratorEventType,
        stage: str,
        *,
        prev_stage: str | None = None,
        error_kind: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Record one stage event, best-effort: telemetry never changes the result."""
        payload: dict[str, object] = {
            "session_id": self.sid,
            "ticket_id": self.task.ticket_id,
            "client": self.task.client,
            "stage": stage,
        }
        if prev_stage is not None:
            payload["prev_stage"] = prev_stage
        if error_kind is not None:
            payload["error_kind"] = error_kind
        if reason is not None:
            payload["reason"] = reason
        payload["started_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        record_event_best_effort(event_type, payload, self.task.ticket_id)

    def blocked(
        self,
        stage: str,
        reason: str,
        details: str,
        *,
        retry_eligible: bool = False,
        plan_draft_fingerprint: str | None = None,
        error_kind: str | None = None,
    ) -> _Exit:
        """A cw-built blocked exit; emits its one ``stage.errored``.

        The event's ``error_kind`` is *reason* unless *error_kind* overrides
        it (a revision cycle that ran reports ``plan_revision_failed``).
        """
        result = plan_blocked(
            ticket_id=self.task.ticket_id,
            worktree=self.worktree,
            reason=reason,
            details=details,
            retry_eligible=retry_eligible,
            plan_draft_fingerprint=plan_draft_fingerprint,
        )
        self.emit(
            OrchestratorEventType.STAGE_ERRORED, stage, error_kind=error_kind or reason
        )
        return _Exit(result)

    def gate_blocked(self, failure: GateFailure, stage: str) -> _Exit:
        return self.blocked(stage, failure.reason, failure.details)

    # -- steps --------------------------------------------------------------

    def mcp_target(self) -> _McpTarget | _Exit:
        """The tracker read path, or the run-time tracker-MCP backstop's block."""
        system = resolve_tracker(self.client.workspace_path) or None
        tickets = self.client.bindings.tickets
        effective_system = effective_tickets_system(tickets, system)
        if effective_system == TRACKER_GITHUB_ISSUES:
            return _McpTarget()
        if tickets is None:
            if not system:
                return _McpTarget()
            return self._mcp_blocked(f"tracker {system!r}: tracker_mcp_gate unset")
        return self._binding_target(tickets, effective_system)

    def _binding_target(
        self, tickets: TicketsBinding, effective_system: str | None
    ) -> _McpTarget | _Exit:
        """The codex MCP read target named by a tickets binding."""
        tracker = effective_system or ""
        server = tickets.mcp_server(CODEX_BACKEND) or ""
        try:
            validate_server_name(server)
        except TrackerIoConfigError as exc:
            return self._mcp_blocked(f"tracker {tracker!r}: {exc}")
        reading = read_backend_mcp(CODEX_BACKEND, server, self.client.workspace_path)
        if reading.state in (McpState.ABSENT, McpState.DISABLED):
            state = reading.state.value
            return self._mcp_blocked(
                f"codex MCP server {server!r} is {state}: {reading.reason}"
            )
        return _McpTarget(server=server)

    def _mcp_blocked(self, details: str) -> _Exit:
        return self.blocked(
            STAGE_PLAN_GENERATED, _PRE_DISPATCH_TRACKER_MCP_REASON, details
        )

    def fetch_ticket(self) -> TicketText | _Exit:
        """The prefetched GitHub ticket, or its retryable missing-context block.

        Blocks too when the snapshot is missing and the ticket carries the
        resolutions marker (:meth:`unrecorded_block`).
        """
        ticket = prefetch_ticket(
            self.task.ticket_id,
            cwd=self.client.workspace_path,
            claimed_ids=claimed_ids(self.task),
            held=claim_hold(self.task),
        )
        if ticket is None:
            return self.blocked(
                STAGE_PLAN_GENERATED,
                PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                f"gh could not fetch ticket {self.task.ticket_id} body/comments",
                retry_eligible=True,
            )
        return self.unrecorded_block(ticket) or ticket

    def unrecorded_block(self, ticket: TicketText) -> _Exit | None:
        """The park for resolutions cw cannot judge without a snapshot (#4653)."""
        if not (self.snapshot_missing and ticket.has_resolutions_marker):
            return None
        return self.blocked(
            STAGE_PLAN_GENERATED,
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            f"cw could not record a ticket snapshot of {self.task.ticket_id} for this "
            "run, and the ticket carries the pre-flight resolutions marker, so cw "
            "cannot tell which resolutions bind. No plan was written. The `codex "
            "plan: ticket snapshot not recorded` warning in the dispatch log names "
            "the error; re-dispatch once it is cleared.",
            retry_eligible=True,
        )

    def prompt(
        self,
        target: _McpTarget,
        resume: ResumeDraft | None,
        facts: ResumeFacts,
        observation: TrackerObservation,
    ) -> str | _Exit:
        """The rendered prompt, or a ``plan_missing_context`` block.

        The turn reads the ticket itself. cw fetches it only when it has no
        snapshot, for :meth:`unrecorded_block`.
        """
        docs_root = command_docs_root()
        if docs_root is None:
            return self.blocked(
                STAGE_PLAN_GENERATED,
                PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                "cw's command-doc tree (packaged cw/data/commands or the cw "
                "source checkout's .claude/commands) is not available",
            )
        if target.github and self.snapshot_missing:
            ticket = self.fetch_ticket()
            if isinstance(ticket, _Exit):
                return ticket
        try:
            return render_plan_prompt(
                ticket_id=self.task.ticket_id,
                client_name=self.client.name,
                docs_root=docs_root,
                resume=resume,
                bindings_block=bindings_block_for(
                    self.client, Harness.CODEX, self.task.ticket_id, stage=Stage.PLAN
                ),
                facts=facts,
                github=target.github,
                claimed_ids=claimed_ids(self.task),
                resolutions_section=resolutions_section_text(
                    self.task.operator_resolutions, self.hardening, observation
                ),
            )
        except RenderError as exc:
            return self.blocked(
                STAGE_PLAN_GENERATED,
                PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                f"render failed: {exc}",
            )

    def turn(
        self,
        prompt: str,
        _target: _McpTarget,
        *,
        schema: dict[str, Any] = PLAN_TURN_SCHEMA,
    ) -> CodexRunResult | _Exit:
        """Launch one turn (the scan, or a revision) in a fresh scratch dir.

        *schema* is the strict ``-o`` schema: the scan's by default, the
        revision turn's for :func:`cw.codex_plan._revise.revise_plan`. The
        turn runs under the read-only guard (:meth:`_guarded_run`). *_target*
        no longer shapes the launch (#4594): the turn has the developer's own
        MCP servers, and only the prompt names the tracker path.
        """
        scratch = _codex_scratch_dir(uuid.uuid4().hex)
        try:
            schema_path = scratch / _SCHEMA_NAME
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            argv = build_codex_exec_argv(
                schema_path=schema_path,
                output_path=scratch / _OUTPUT_NAME,
                model=self.model,
                reasoning_effort=self.reasoning_effort,
            )
            require_plan_approval_argv(argv)
            return self._guarded_run(argv, prompt)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    @property
    def owner(self) -> TurnOwner:
        """The read-only guard identity of this run's turns (#4249)."""
        return TurnOwner.for_task(self.task, tolerated=tolerated_paths(self.client))

    def _guarded_run(self, argv: list[str], prompt: str) -> CodexRunResult | _Exit:
        """Run one turn under the ``codex-plan`` read-only guard (#4249).

        The turn may write :data:`PLAN_AUTHORED_PATHS` and nothing else. A refusal
        (any other write, an unverifiable after-state, or a before-snapshot that
        could not be read) is a non-retryable block with the guard's reason and
        details. cw then parses nothing the turn wrote, but a comment the turn
        already posted stays on the ticket.
        """
        guard = self.owner.guard(self.worktree, PLAN_ROLE, authored=PLAN_AUTHORED_PATHS)
        try:
            guard.before()
            try:
                return self.runner.run(self.worktree, argv, None, stdin=prompt)
            finally:
                guard.verify()
        except ReadOnlyTurnRefusedError as exc:
            return self.blocked(STAGE_PLAN_GENERATED, exc.reason, exc.details)

    def turn_failure(self, run: CodexRunResult) -> _Exit | None:
        """A failed launch: usage limit, model capacity (both retryable) or error.

        Classified by the shared :func:`~cw.codex_review._classify_turn_failure`,
        which redacts stderr and carries codex's message (#4171).
        """
        failed = _classify_turn_failure(run, label="PLAN")
        if failed is None:
            return None
        return self.blocked(
            STAGE_PLAN_GENERATED,
            failed.reason,
            failed.details,
            retry_eligible=failed.retry_eligible,
        )


@dataclass(frozen=True)
class _Round:
    """What the round read: the tracker and the draft before its turn, and the
    tracker again *after* it (``None`` when no turn ran).

    *prior_block* is a non-GitHub resumed round's leading block from before the
    resume gate; *standing* is what :func:`standing_park` made of it.
    """

    state: TrackerState
    resume: ResumeDraft | None
    target: _McpTarget
    settlements: tuple[PlanSettlement, ...] = ()
    row_delta: bool = False
    after: TrackerState | None = None
    prior_block: LeadingBlock | None = None
    standing: PlanLedger | None = None

    @property
    def claims_state(self) -> TrackerState:
        """The state the turn's settlement claims are checked against."""
        return self.after or self.state


def _settle_claims(
    run: _Run, result: AutoDevResult, round_: _Round
) -> tuple[AutoDevResult, SettleOutcome]:
    """Validate the turn's settlement claims; accepted ones join the book."""
    if round_.resume is None:
        return result, SettleOutcome()
    state = round_.claims_state
    outcome = validate_settlements(
        round_.settlements,
        park=state.park,
        settled=run.book.block.settled,
        sources=settlement_sources(
            run.task.operator_resolutions, state.observation.resolutions_comments
        ),
    )
    run.book.update(settled=(*run.book.block.settled, *outcome.settled_entries()))
    return _with_friction(result, outcome.friction(state.park.ordinal)), outcome


def _route(
    run: _Run,
    plan_text: str,
    check: ApprovalCheck,
    outcome: SettleOutcome,
    round_: _Round,
) -> _Exit:
    """The stub check, then the cap, then park or complete."""
    stubs = unresolved_stubs(plan_text)
    if stubs:
        return _consolidated_block(
            run,
            plan_text,
            check,
            reason=DEFERRED_STUB_UNRESOLVED_BLOCKER_REASON,
            details="deferred premise stub(s) still unresolved after the scan: "
            + "; ".join(stubs),
        )
    status = check.result.status
    if status not in PARK_STATUSES:
        posted = round_.claims_state.park
        park = RoundPark(posted.last_ordinal, round_.standing, posted.decision_unposted)
        revise = functools.partial(review_rounds, target=round_.target, park=park)
        return _complete(run, check.result, plan_text, revise=revise)
    if cap_check(run.book, status):
        details = unconverged_details(check.result, round_.state.observation)
        return _consolidated_block(
            run,
            plan_text,
            check,
            reason=AMBIGUITY_SCAN_UNCONVERGED_BLOCKER_REASON,
            details=details,
        )
    evidence = outcome.evidence()
    if evidence is not None and status in EXIT_STATUSES:
        stamped = check.result.model_copy(
            update={"resolution_consumed": True, "resolution_evidence": evidence}
        )
        check = replace(check, result=stamped)
    return _park(run, plan_text, check)


def _after_turn(
    run: _Run, plan_text_raw: str, result: AutoDevResult, round_: _Round
) -> _Exit:
    """Steps 5-7 for a parsed turn (or the fast path's synthesized result)."""
    if result.status == PLAN_NO_OP:
        return _Exit(result)
    if result.status == PLAN_BLOCKED:
        reason = result.blocker.reason if result.blocker is not None else PLAN_BLOCKED
        run.emit(
            OrchestratorEventType.STAGE_ERRORED, STAGE_PLAN_GENERATED, error_kind=reason
        )
        return _Exit(stamp_turn_blocked(result))
    plan_text = clean_plan_text(plan_text_raw)
    friction = [RESUME_FRICTION] if round_.resume is not None else []
    result = _with_friction(result, [*friction, *round_.state.source.friction])
    failure = _gate(result, plan_text)
    if failure is not None:
        return run.gate_blocked(failure, STAGE_PLAN_GENERATED)
    check = check_large_tier_approval(
        result, run.task, compute_plan_draft_fingerprint(plan_text)
    )
    settled, outcome = _settle_claims(run, check.result, round_)
    note_answered_decisions(run, outcome, round_.claims_state)
    # Off GitHub the pre-turn read is the stored snapshot: absent or a round old.
    seen = round_.state if round_.target.github else round_.claims_state
    settle_fingerprint(run.book, seen.observation, row_delta=round_.row_delta)
    return _route(run, plan_text, replace(check, result=settled), outcome, round_)


def _fast_path(run: _Run, gate: GateOutcome, round_: _Round) -> _Exit:
    """The approved draft, taken with no turn: cw synthesizes the sentinel."""
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_PLAN_GENERATED,
        prev_stage=STAGE_INTAKE,
    )
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_SCAN_SKIPPED,
        prev_stage=STAGE_PLAN_GENERATED,
        reason=gate.reason,
    )
    result = synthesize_fast_path_result(run, gate.body)
    return _after_turn(run, gate.body, result, round_)


def _facts(run: _Run, round_: _Round) -> ResumeFacts:
    park = round_.state.park
    return ResumeFacts(
        park_ordinal=park.ordinal,
        settled_ids=tuple(e.partition(": ")[0] for e in run.book.block.settled),
        scan_round=run.book.block.scan_round,
        unposted_park=park.unposted_decision_body,
        ledger_numbered=park.ledger_numbered,
    )


def _resumes_approved(run: _Run, round_: _Round) -> bool:
    """Whether the scan resumes a draft the row approves (off GitHub only).

    On GitHub such a draft takes the fast path and no turn runs.
    """
    return (
        not round_.target.github
        and round_.resume is not None
        and fast_path_reason(run.task, round_.resume.body) == APPROVED_FINGERPRINT_MATCH
    )


def _launch_scan(
    run: _Run, target: _McpTarget, round_: _Round, *, approved: bool
) -> PlanTurn | _Exit:
    """Render, launch and parse the scan turn; its post report joins the log."""
    prompt = run.prompt(
        target, round_.resume, _facts(run, round_), round_.state.observation
    )
    if isinstance(prompt, _Exit):
        return prompt
    turn = run.turn(prompt, target)
    if isinstance(turn, _Exit):
        return turn
    parsed = parse_plan_turn(
        turn.output_file_content,
        ticket_id=run.task.ticket_id,
        worktree=run.worktree,
        approved_draft=approved,
    )
    failed = run.turn_failure(turn)
    if failed is not None:
        # A turn that failed after posting still posted: keep its report.
        run.posts.add(parsed.posted_comment_ids, parsed.post_failure_reason)
        return failed
    if isinstance(parsed, PlanTurnFailure):
        run.posts.add(parsed.posted_comment_ids, parsed.post_failure_reason)
        return run.blocked(STAGE_PLAN_GENERATED, parsed.reason, parsed.details)
    run.posts.report(
        parsed.posted_comment_ids,
        parsed.post_failure_reason,
        label="PLAN",
        expected=parsed.result.status not in OWN_EXIT_STATUSES,
    )
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_PLAN_GENERATED,
        prev_stage=STAGE_INTAKE,
    )
    return parsed


def _adopt_scan(
    run: _Run, draft: DraftTurn, result: AutoDevResult, *, require_change: bool
) -> tuple[str, AutoDevResult] | _Exit:
    """The scan's draft and its questions, taken over by cw; or a block."""
    try:
        body = adopt_draft(
            run.worktree, draft, book=run.book.block, require_change=require_change
        )
        why = "the PLAN turn left .cw/plan-draft.md missing, empty or unchanged"
    except OSError as exc:
        body = None
        why = f".cw/plan-draft.md could not be rewritten ({type(exc).__name__})"
    if body is None:
        return run.blocked(STAGE_PLAN_GENERATED, CODEX_PLAN_ARTIFACT_MISSING, why)
    checked = reconcile_questions(run.worktree, result)
    if isinstance(checked, GateFailure):
        return run.gate_blocked(checked, STAGE_PLAN_GENERATED)
    return body, checked


def _scan(run: _Run, target: _McpTarget, round_: _Round) -> _Exit:
    """Steps 3-4: the scan turn, then cw's checks of what it left behind.

    Every exit before ``draft.keep()`` puts the pre-turn draft back.
    """
    approved = _resumes_approved(run, round_)
    with draft_turn(
        run.worktree,
        client=run.client.name,
        ticket_id=run.task.ticket_id,
        log=run.posts,
    ) as draft:
        clear_plan_questions(run.worktree)
        launched = datetime.now(UTC)
        parsed = _launch_scan(run, target, round_, approved=approved)
        if isinstance(parsed, _Exit):
            return parsed
        if parsed.result.status in OWN_EXIT_STATUSES:
            # The turn's own exit: it wrote no plan for cw to read.
            return _after_turn(run, "", parsed.result, round_)
        adopted = _adopt_scan(
            run, draft, parsed.result, require_change=round_.resume is None
        )
        if isinstance(adopted, _Exit):
            return adopted
        body, result = adopted
        if approved:
            result = complete_approved_draft(result)
        after = post_turn_state(run, round_, parsed.posted_comment_ids, launched)
        run = replace(run, hardening=hardening_text(after.observation))
        waited = round_.prior_block is not None
        parked = source_park(run, after) if waited else None
        if parked is not None:
            draft.restore()  # the park, and the approval, are about this draft
            return parked()
        round_ = replace(
            round_,
            settlements=parsed.settlements,
            after=after,
            standing=standing_park(run, after, round_.prior_block),
        )
        repaired = repair_gate_set_b(
            run, result, body, target, stage=STAGE_PLAN_GENERATED
        )
        if isinstance(repaired, _Exit):
            return repaired
        if _gate(result, repaired) is None:
            draft.keep()
        return _after_turn(run, repaired, result, round_)


def _resumed(run: _Run, round_: _Round, resume: ResumeDraft) -> _Exit:
    """The resume gate, then the fast path (GitHub only) or the scan."""
    target = round_.target
    if run.snapshot_missing:
        # Before the gate: a delta or the fast path would act on resolutions cw
        # could not judge.
        ticket = run.fetch_ticket()
        if isinstance(ticket, _Exit):
            return ticket
    if not target.github:
        # The gate may apply a source; that is news to the decision park.
        round_ = replace(round_, prior_block=run.book.block)
    gate = resume_gate(run, target, resume, round_.state)
    if isinstance(gate, _Exit):
        return gate
    run = gate.run
    round_ = replace(round_, row_delta=gate.row_delta)
    if gate.body != resume.body:
        round_ = replace(round_, resume=replace(resume, body=gate.body))
    if gate.fast_path and target.github:
        return _fast_path(run, gate, round_)
    return _scan(run, target, round_)


def _restore_interrupted(run: _Run) -> _Exit | None:
    """Undo the draft edit of a driver killed mid-turn, then read its leading block.

    The run's book was built from the file as the killed turn left it.
    """
    client, ticket_id = run.client.name, run.task.ticket_id
    try:
        restore_interrupted_draft(
            client=client, ticket_id=ticket_id, worktree=run.worktree
        )
    except SnapshotRefusedError:
        # No path for this id, so no record was ever written.
        return None
    except (OSError, ValueError) as exc:
        return run.blocked(
            STAGE_PLAN_GENERATED,
            AGENT_BLOCK_BLOCKER_REASON,
            "the draft an interrupted PLAN turn left could not be restored from "
            f"{pre_turn_draft_path(client, ticket_id)} ({type(exc).__name__})",
        )
    run.book.block = on_disk_leading_block(run.worktree)
    return None


def _plan(run: _Run) -> _Exit:
    """Step 0 (draft restore, origin sync), steps 1-2 (tracker, gate), the scan."""
    unrestored = _restore_interrupted(run)
    if unrestored is not None:
        return unrestored
    behind = origin_sync_block(
        client=run.client, worktree=run.worktree, ticket_id=run.task.ticket_id
    )
    if behind is not None:
        return _Exit(behind)
    target = run.mcp_target()
    if isinstance(target, _Exit):
        return target
    ctx = snapshot_context(run, target)
    snapshot = tracker_snapshot(run, target, ctx)
    state = tracker_state(snapshot, ctx, run.task)
    state = replace(state, park=effective_park_state(snapshot, readable_ledger(run)))
    run = replace(
        run,
        hardening=hardening_text(state.observation),
        snapshot_missing=target.github and snapshot is None,
        posts_to_github=target.github,
    )
    resume = read_resume_draft(run.worktree)
    round_ = _Round(state=state, resume=resume, target=target)
    if resume is None:
        return _scan(run, target, round_)
    return _resumed(run, round_, resume)


def _execute(run: _Run) -> None:
    """Plan, complete through the door, then emit ``session.completed``."""
    exit_ = _plan(run)
    result = run.posts.stamp(
        _with_friction(exit_.result, [*run.reemit.friction, *run.ledger_friction])
    )
    payload = with_usage_friction(result.model_dump(mode="json"), run.usage)
    complete_session_through_door(run.sid, payload, usage=run.usage)
    flush_late_usage(run.sid, run.usage)
    record_event_best_effort(
        OrchestratorEventType.SESSION_COMPLETED,
        {
            "session_id": run.sid,
            "ticket_id": run.task.ticket_id,
            "session_name": run.sess_name,
        },
        run.task.ticket_id,
    )


def run_plan_stage_and_complete(
    *,
    runner: CodexRunner,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    sid: str,
    sess_name: str,
    model: str | None,
    reasoning_effort: str | None,
    usage: UsageAccumulator = NO_USAGE,
) -> None:
    """Run the codex PLAN stage for *task* and complete session *sid*.

    *model* and *reasoning_effort* are the PLAN stage's resolved
    ``StageExecutorConfig`` values; no sandbox or timeout setting is read.
    *usage* (#3063) is the run's accumulator; its recording runner is already
    inside *runner*.
    """
    run = _Run(
        runner=runner,
        task=task,
        client=client,
        worktree=worktree,
        sid=sid,
        sess_name=sess_name,
        model=model,
        reasoning_effort=reasoning_effort,
        usage=usage,
        book=RoundBook(on_disk_leading_block(worktree)),
    )
    run_guarded_stage(
        client_name=client.name,
        task=task,
        worktree=worktree,
        sid=sid,
        stage_reached=STAGE1_PLAN,
        body=lambda: _execute(run),
        usage=usage,
        decorate=run.posts.stamp,
    )


__all__ = ["run_plan_stage_and_complete"]
