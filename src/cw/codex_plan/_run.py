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
   runs no turn at all.
3. Otherwise resolve cw's command-doc tree, prefetch the GitHub ticket and
   render the prompt (any failure blocks ``plan_missing_context``), then
   launch one read-only ``codex exec`` turn with no timeout (ADR-0014).
4. Parse the ``-o`` document strictly and stamp the sentinel.
5. The model's text, cleaned, is the plan; cw validates its settlement
   claims, settles the tracker fingerprint, checks the deferred stubs and
   runs the round counter and cap.
6. Gate set B, then the two review stations (binding on a completing exit,
   advisory on a park), then the artifacts and the fingerprint binding.
7. Record plan decisions, complete through the door, post, and emit
   ``session.completed``.

Every ``blocked`` result goes through :meth:`_Run.blocked`, which emits one
``stage.errored`` event. The three stage events are driver-emitted, never
model-emitted.
"""

from __future__ import annotations

import functools
import json
import logging
import shutil
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    AMBIGUITY_SCAN_UNCONVERGED_BLOCKER_REASON,
    DEFERRED_STUB_UNRESOLVED_BLOCKER_REASON,
    PLAN_MISSING_CONTEXT_BLOCKER_REASON,
)
from cw.backend_mcp_config import McpState, read_backend_mcp
from cw.bindings_block import bindings_block_for, effective_tickets_system
from cw.codex_plan._approval import (
    NO_APPROVAL,
    ApprovalFacts,
    approval_facts,
    unbound_token_reason,
)
from cw.codex_plan._argv import require_plan_approval_argv
from cw.codex_plan._decisions import note_answered_decisions
from cw.codex_plan._exits import (
    _complete,
    _consolidated_block,
    _Exit,
    _gate,
    _park,
    _with_friction,
)
from cw.codex_plan._post import CommentNotes, post_plan_comment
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
)
from cw.codex_plan._resume import (
    EXIT_STATUSES,
    GateOutcome,
    RoundBook,
    TrackerState,
    cap_check,
    resume_gate,
    settle_fingerprint,
    synthesize_fast_path_result,
    tracker_state,
    unconverged_details,
)
from cw.codex_plan._rounds import review_rounds
from cw.codex_plan._settle import (
    SettleOutcome,
    unresolved_stubs,
    validate_settlements,
)
from cw.codex_plan._tracker import hardening_text, resolutions_section_text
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
from cw.exceptions import CwError
from cw.gh.issues import PLAN_APPROVED_AUDIT_PREFIX
from cw.models import CODEX_BACKEND, OrchestratorEventType
from cw.models.bindings import Harness, TicketsBinding
from cw.models.enums import StageIdentifier
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.posted_comments import claim_hold, claimed_ids
from cw.read_only_guard import PLAN_ROLE, ReadOnlyTurnRefusedError, TurnOwner
from cw.stage_verification.plan_gates import (
    ApprovalCheck,
    GateFailure,
    check_large_tier_approval,
)
from cw.ticket_snapshot import context_for_client, record_snapshot_from_github
from cw.tolerated_paths import tolerated_paths
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker
from cw.tracker_io import TrackerIoConfigError
from cw.tracker_io._argv import validate_server_name

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._result import ResumeDraft
    from cw.codex_plan._tracker import TrackerObservation
    from cw.codex_runner import CodexRunner, CodexRunResult
    from cw.models import ClientConfig, TicketTask
    from cw.plan_review import PlanSettlement
    from cw.ticket_snapshot import SnapshotContext, TicketSnapshot

_log = logging.getLogger(__name__)


def _record_ticket_snapshot(
    ticket_id: str, client_name: str, cwd: Path
) -> TicketSnapshot | None:
    """Fetch and record this run's GitHub snapshot; ``None`` on failure.

    A failure is not fatal by itself: the run goes on without the ticket's
    resolutions, and parks when the ticket carries their marker (#4653).

    The returned snapshot is the one the resume gate reads (#3464): never the
    row's stored snapshot, which has no freshness check and after a failed
    fetch would be the previous round's. The PLAN prompt is still built from
    ``prefetch_ticket``, a separate ``gh`` call, so the two can differ if the
    issue changed between calls (named T1 limitation, source skew). Sources
    for the log are the row (``task.ticket_id``, ``task.client``).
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


#: The intake stage identifier (the ``prev_stage`` of the generated event).
STAGE_INTAKE: Final = StageIdentifier.S0_INTAKE.value

_SCHEMA_NAME: Final = "plan-schema.json"
_OUTPUT_NAME: Final = "plan-output.json"


@dataclass(frozen=True)
class _McpTarget:
    """The turn's tracker read path: GitHub prefetch, or one MCP server."""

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
    #: What the park text says a ticket comment can do; set once the tracker is read.
    approval_notes: CommentNotes = field(default_factory=CommentNotes)
    #: The ticket's own binding resolutions (its body section or one comment),
    #: verbatim; empty when none binds. Set once the tracker is read (#4653).
    hardening: str = ""
    #: This GitHub run could not record the ticket snapshot (#4653).
    snapshot_missing: bool = False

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
        """The rendered prompt, or a ``plan_missing_context`` block."""
        docs_root = command_docs_root()
        if docs_root is None:
            return self.blocked(
                STAGE_PLAN_GENERATED,
                PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                "cw's command-doc tree (packaged cw/data/commands or the cw "
                "source checkout's .claude/commands) is not available",
            )
        ticket = self.fetch_ticket() if target.github else None
        if isinstance(ticket, _Exit):
            return ticket
        try:
            return render_plan_prompt(
                ticket_id=self.task.ticket_id,
                docs_root=docs_root,
                ticket=ticket,
                resume=resume,
                bindings_block=bindings_block_for(
                    self.client, Harness.CODEX, self.task.ticket_id
                ),
                facts=facts,
                claimed_ids=claimed_ids(self.task),
                # cw's approval audit comment is evidence of nothing in this turn.
                binding_comments=None
                if target.github
                else [
                    comment
                    for comment in observation.granting_comments
                    if PLAN_APPROVED_AUDIT_PREFIX not in str(comment["body"])
                ],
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
        """Launch one read-only turn (the scan, or a revision) in a fresh scratch dir.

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

        A refusal (a write, an unverifiable after-state, or a before-snapshot
        that could not be read) is a non-retryable block with the guard's
        reason and details; nothing the turn wrote is parsed or posted.
        """
        guard = self.owner.guard(self.worktree, PLAN_ROLE)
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
    """What the round read before its turn: the tracker state and the draft."""

    state: TrackerState
    resume: ResumeDraft | None
    target: _McpTarget
    settlements: tuple[PlanSettlement, ...] = ()
    row_delta: bool = False
    approval: ApprovalFacts = NO_APPROVAL


def _settle_claims(
    run: _Run, result: AutoDevResult, round_: _Round
) -> tuple[AutoDevResult, SettleOutcome]:
    """Validate the turn's settlement claims; accepted ones join the book."""
    if round_.resume is None:
        return result, SettleOutcome()
    state = round_.state
    outcome = validate_settlements(
        round_.settlements,
        park=state.park,
        settled=run.book.block.settled,
        comment_ids=state.observation.settling_comment_ids,
        row_rounds=[resolution.round for resolution in run.task.operator_resolutions],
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
            note="A deferred premise is still a PENDING stub after this scan, "
            "so the round blocks instead of parking or completing:\n\n"
            + "\n".join(stubs),
        )
    status = check.result.status
    if status not in PARK_STATUSES:
        revise = functools.partial(
            review_rounds,
            target=round_.target,
            approval=round_.approval,
            park_ordinal=round_.state.park.ordinal,
        )
        return _complete(run, check.result, plan_text, revise=revise)
    if cap_check(run.book, status):
        details = unconverged_details(check.result, round_.state.observation)
        return _consolidated_block(
            run,
            plan_text,
            check,
            reason=AMBIGUITY_SCAN_UNCONVERGED_BLOCKER_REASON,
            details=details,
            note=f"The round cap is reached: {details}. Answer the items above, "
            "then re-dispatch.",
        )
    evidence = outcome.evidence()
    if evidence is not None and status in EXIT_STATUSES:
        stamped = check.result.model_copy(
            update={"resolution_consumed": True, "resolution_evidence": evidence}
        )
        check = replace(check, result=stamped)
    return _park(run, plan_text, check)


def _approve(
    run: _Run, result: AutoDevResult, plan_text: str, round_: _Round
) -> tuple[ApprovalCheck, _Round]:
    """The approval facts (before the settle moves the anchor) and the gate."""
    facts = approval_facts(
        run.task,
        round_.state.observation,
        run.book.block.last_evaluated,
        row_delta=round_.row_delta,
        settlements=round_.settlements,
        resolutions_source=round_.state.source.current,
        resume=round_.resume,
    )
    check = check_large_tier_approval(
        result,
        run.task,
        compute_plan_draft_fingerprint(plan_text),
        alternate=facts.alternate,
        comment=facts.comment_approval(plan_text),
    )
    return check, replace(round_, approval=facts)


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
        return _Exit(result)
    plan_text = clean_plan_text(plan_text_raw)
    friction = [RESUME_FRICTION] if round_.resume is not None else []
    result = _with_friction(result, [*friction, *round_.state.source.friction])
    failure = _gate(result, plan_text)
    if failure is not None:
        return run.gate_blocked(failure, STAGE_PLAN_GENERATED)
    check, round_ = _approve(run, result, plan_text, round_)
    settled, outcome = _settle_claims(run, check.result, round_)
    note_answered_decisions(run, outcome, round_.state)
    settle_fingerprint(run.book, round_.state.observation, row_delta=round_.row_delta)
    return _route(run, plan_text, replace(check, result=settled), outcome, round_)


def _tracker_snapshot(
    run: _Run, target: _McpTarget, ctx: SnapshotContext
) -> TicketSnapshot | None:
    """This run's live GitHub snapshot, or the row's stored one elsewhere.

    On GitHub the stored snapshot is never read: a failed live fetch is the
    unobserved shape, not the previous round's snapshot.
    """
    if target.github:
        return _record_ticket_snapshot(
            run.task.ticket_id, run.task.client, run.client.workspace_path
        )
    return ctx.resolve(run.task, "plan")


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


def _scan(run: _Run, target: _McpTarget, round_: _Round) -> _Exit:
    """Steps 3-4: render, launch and parse the scan turn."""
    facts = ResumeFacts(
        park_ordinal=round_.state.park.ordinal,
        settled_ids=tuple(e.partition(": ")[0] for e in run.book.block.settled),
        scan_round=run.book.block.scan_round,
    )
    prompt = run.prompt(target, round_.resume, facts, round_.state.observation)
    if isinstance(prompt, _Exit):
        return prompt
    turn = run.turn(prompt, target)
    if isinstance(turn, _Exit):
        return turn
    failed = run.turn_failure(turn)
    if failed is not None:
        return failed
    parsed = parse_plan_turn(
        turn.output_file_content, ticket_id=run.task.ticket_id, worktree=run.worktree
    )
    if isinstance(parsed, PlanTurnFailure):
        return run.blocked(STAGE_PLAN_GENERATED, parsed.reason, parsed.details)
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_PLAN_GENERATED,
        prev_stage=STAGE_INTAKE,
    )
    round_ = replace(round_, settlements=parsed.settlements)
    repaired = repair_gate_set_b(
        run,
        parsed.result,
        parsed.plan_markdown,
        target,
        stage=STAGE_PLAN_GENERATED,
    )
    if isinstance(repaired, _Exit):
        return repaired
    return _after_turn(run, repaired, parsed.result, round_)


def _resumed(run: _Run, round_: _Round, resume: ResumeDraft) -> _Exit:
    """The resume gate, then the fast path or the scan."""
    target = round_.target
    if run.snapshot_missing:
        # Before the gate: a delta or the fast path would act on resolutions cw
        # could not judge.
        ticket = run.fetch_ticket()
        if isinstance(ticket, _Exit):
            return ticket
    gate = resume_gate(run, target, resume, round_.state)
    if isinstance(gate, _Exit):
        return gate
    run = gate.run
    round_ = replace(round_, row_delta=gate.row_delta)
    if gate.body != resume.body:
        round_ = replace(round_, resume=replace(resume, body=gate.body))
    if gate.fast_path:
        return _fast_path(run, gate, round_)
    return _scan(run, target, round_)


def _plan(run: _Run) -> _Exit:
    """Step 0 (origin sync), steps 1-2 (tracker state, resume gate), then the scan."""
    behind = origin_sync_block(
        client=run.client, worktree=run.worktree, ticket_id=run.task.ticket_id
    )
    if behind is not None:
        return _Exit(behind)
    target = run.mcp_target()
    if isinstance(target, _Exit):
        return target
    ctx = context_for_client(run.client, run.worktree, resolve_login=False)
    if target.github:
        # The binding-first target read the ticket from GitHub (an unset
        # tracker included), so its live snapshot binds by the GitHub rules.
        ctx = replace(ctx, github=True)
    snapshot = _tracker_snapshot(run, target, ctx)
    state = tracker_state(snapshot, ctx, run.task)
    notes = CommentNotes(
        comments_need_snapshot=not target.github,
        comment_path=bool(ctx.operator_ids),
        unbound_reason=unbound_token_reason(state.observation),
        body_association_unknown=state.observation.body_association_unknown,
    )
    run = replace(
        run,
        approval_notes=notes,
        hardening=hardening_text(state.observation),
        snapshot_missing=target.github and snapshot is None,
    )
    resume = read_resume_draft(run.worktree)
    round_ = _Round(state=state, resume=resume, target=target)
    if resume is None:
        return _scan(run, target, round_)
    return _resumed(run, round_, resume)


def _execute(run: _Run) -> None:
    """Plan, complete through the door, post, then emit ``session.completed``."""
    exit_ = _plan(run)
    result = _with_friction(exit_.result, [*run.reemit.friction, *run.ledger_friction])
    payload = with_usage_friction(result.model_dump(mode="json"), run.usage)
    complete_session_through_door(run.sid, payload, usage=run.usage)
    if exit_.post_text is not None:
        post_plan_comment(
            task=run.task,
            client=run.client,
            worktree=run.worktree,
            sid=run.sid,
            text=exit_.post_text,
            artifact_path=exit_.artifact_path,
            kind=exit_.kind,
        )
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
    )


__all__ = ["run_plan_stage_and_complete"]
