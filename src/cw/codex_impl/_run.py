"""The codex IMPL stage, end to end (#3061, RFC 0018 C2).

:func:`run_impl_stage_and_complete` is what ``cw codex run --stage impl`` runs.
Everything happens inside :func:`cw.codex_stage_completion.run_guarded_stage`,
so a stage fault completes the session as ``unexpected_error`` at
``stage2_impl`` and returns the claimed row to PENDING. The ordered flow:

1. Pre-turn: the plan (recovered when absent), the rendered prompt, the live-PR
   bind of any review feedback, the branch guards and the read-only
   default-branch probe. Any failure blocks before a turn. cw reads no ticket
   and needs no stored snapshot (#4602).
2. The clean-start baseline, the conflict merge (any conflicting row), and the
   pinned quality gates.
   The newest preserved ref of an earlier refused attempt is re-applied to the
   clean tree when it matches this commit and plan (RFC 0024 I2, #4252).
3. One write-capable ``codex exec`` turn with no timeout (ADR-0014). The turn
   never stages, commits or pushes. It reads the ticket and posts its own
   comment (#4602). cw records any ticket document it submitted.
4. cw restores ``.cw/plan.md`` (#3920), measures the turn, then runs gate 1
   (empty diff), the file fence, the growth guard (repair rows), gate 2 (scope
   conformance), the quality gates and gate 4 (ruff and mypy on the touched
   Python files, #3531). A refused turn is preserved under a ref and the tree
   is restored.
5. cw makes the one commit (with the ``Auto-Dev-Stage: impl-complete``
   trailer), pushes it and verifies origin's tip, stamps the sentinel and
   completes through the door.

Every ``blocked`` result goes through :meth:`_Run.blocked`, which emits one
``stage.errored`` event. The stage events are driver-emitted, never
model-emitted. cw makes no tracker post, not even for a block it builds. What the
turn reported posting is collected as soon as the turn ends and stamped on every
result, the unexpected-error one included.

Steps 1-2 live in :mod:`cw.codex_impl._pre_turn` and steps 4-5 in
:mod:`cw.codex_impl._post_turn` (#4174); this module keeps :class:`_Run`, the
turn and the flow.
"""

from __future__ import annotations

import functools
import json
import logging
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw._git import git_output
from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.bindings_block import bindings_block_for, tickets_on_github
from cw.codex_fix_loop.cycle_restore import preserve_and_reset
from cw.codex_fix_loop.provenance import (
    ProvenanceSeed,
    RepairRecord,
    digest_plan_text,
    refusal_record,
)
from cw.codex_impl._argv import require_impl_approval_argv
from cw.codex_impl._post import STAGE_IMPL_STARTED, early_stamp, finish
from cw.codex_impl._post_turn import _after_turn, _push
from cw.codex_impl._pre_turn import (
    _CYCLE,
    _prepare,
    _start,
    fence_allowlist,
    merge_files,
    merge_head,
)
from cw.codex_impl._prompt import IMPL_DOCS, IMPL_TURN_SCHEMA, render_impl_prompt
from cw.codex_impl._reapply import run_with_reapply
from cw.codex_impl._result import (
    ImplTurnFailure,
    impl_blocked,
    impl_empty_diff_result,
    parse_impl_turn,
)
from cw.codex_impl._resume import advance_payload
from cw.codex_plan._prompt import command_docs_root
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import (
    STAGE2_IMPL,
    _classify_turn_failure,
    _codex_scratch_dir,
)
from cw.codex_review_signals import record_event_best_effort
from cw.codex_runner import build_codex_exec_argv
from cw.codex_stage_completion import (
    STAGE_FAULTS,
    complete_session_through_door,
    run_guarded_stage,
    with_usage_friction,
)
from cw.codex_usage import NO_USAGE, UsageAccumulator
from cw.contract_manifest import RenderError
from cw.models import OrchestratorEventType
from cw.models.bindings import Harness
from cw.models.branch import resolve_base_branch
from cw.models.enums import Stage, StageIdentifier
from cw.plan_ledger import PLAN_OBLIGATIONS_UNREADABLE, LedgerUntrustedError
from cw.posted_comments import claimed_ids
from cw.stage_verification.baseline import stage_cycle
from cw.stage_verification.fence import staged_set_breach
from cw.stage_verification.impl_block import (
    IMPL_BLOCKED,
    IMPL_FAILED,
    ImplBlock,
)
from cw.stage_verification.impl_feedback import abort_leftover_merge
from cw.stage_verification.impl_gates import fence_block, staged_totals
from cw.stage_verification.impl_plan_pin import pin_plan, restore_plan
from cw.stage_verification.impl_resume import Disposition
from cw.stage_verification.posted_text import redact_and_cap
from cw.ticket_snapshot import ingest_pending

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_fix_loop.restore_report import CycleRestore
    from cw.codex_impl._gate_repair import GateRepair
    from cw.codex_impl._pre_turn import _Flow, _Pre
    from cw.codex_impl._result import ImplTurn
    from cw.codex_runner import CodexRunner, CodexRunResult
    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger(__name__)

#: The stage identifiers the driver's stage events carry.
STAGE_PLAN_REVIEWED: Final = StageIdentifier.S1_PLAN_REVIEWED.value

_SCHEMA_NAME: Final = "impl-schema.json"
_OUTPUT_NAME: Final = "impl-output.json"


@dataclass(frozen=True)
class _Run:
    """Everything one IMPL run needs; methods are the flow's steps."""

    runner: CodexRunner
    task: TicketTask
    client: ClientConfig
    worktree: Path
    sid: str
    sess_name: str
    model: str | None
    reasoning_effort: str | None
    usage: UsageAccumulator = NO_USAGE
    #: What the turn reported posting (#4602); shared by every copy of the run.
    posts: TurnLog = field(default_factory=TurnLog)

    @property
    def repair(self) -> bool:
        """Whether the row carries review feedback (a repair entry)."""
        return self.task.review_feedback is not None

    # Both codex executors carry this; their _Run classes differ only in harness.
    @property
    def base_branch(self) -> str:
        """The row's merge target: its base, else the client default (S3b)."""
        return resolve_base_branch(self.client, self.task)

    # -- events -------------------------------------------------------------

    def emit(
        self,
        event_type: OrchestratorEventType,
        stage: str,
        *,
        prev_stage: str,
        error_kind: str | None = None,
    ) -> None:
        """Record one stage event, best-effort: telemetry never changes the result."""
        payload: dict[str, object] = {
            "session_id": self.sid,
            "ticket_id": self.task.ticket_id,
            "client": self.task.client,
            "stage": stage,
            "prev_stage": prev_stage,
        }
        if error_kind is not None:
            payload["error_kind"] = error_kind
        payload["started_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        record_event_best_effort(event_type, payload, self.task.ticket_id)

    # -- blocks -------------------------------------------------------------

    def blocked(
        self,
        block: ImplBlock,
        *,
        flow: _Flow | None = None,
        repair: GateRepair | None = None,
    ) -> AutoDevResult:
        """A cw-built blocked exit; emits its one ``stage.errored``.

        With *flow* the refused turn's edits are measured against the flow's
        base, pinned under ``refs/cw/refused-cycles/`` (with a provenance
        record, which names *repair* when a gate repair turn ran) and the
        worktree is reset, so the next run starts clean.
        """
        measured = None
        if flow is not None:
            measured = self._measure_and_restore(flow, block, repair)
        if block.status == IMPL_BLOCKED:
            result = impl_blocked(
                ticket_id=self.task.ticket_id,
                worktree=self.worktree,
                reason=block.reason,
                details=block.details,
                retry_eligible=block.retry_eligible,
                measured=measured,
            )
        else:
            result = impl_empty_diff_result(
                ticket_id=self.task.ticket_id,
                worktree=self.worktree,
                details=block.details,
                measured=measured,
            )
        self._errored(block.reason)
        return result

    def refused(
        self, block: ImplBlock, flow: _Flow, *, repair: GateRepair | None = None
    ) -> AutoDevResult:
        """A block after the turn ran: measure, preserve under a ref and restore."""
        return self.blocked(block, flow=flow, repair=repair)

    def pass_through(self, result: AutoDevResult, flow: _Flow) -> AutoDevResult:
        """A model-reported ``blocked`` result: restore the tree, keep its reason."""
        blocker = result.blocker
        block = (
            ImplBlock(blocker.reason, blocker.details)
            if blocker is not None
            else ImplBlock(IMPL_FAILED, "")
        )
        self._measure_and_restore(flow, block, None)
        self._errored(block.reason)
        return result

    def _errored(self, reason: str) -> None:
        self.emit(
            OrchestratorEventType.STAGE_ERRORED,
            STAGE_IMPL_STARTED,
            prev_stage=STAGE_PLAN_REVIEWED,
            error_kind=reason,
        )

    def _measure_and_restore(
        self, flow: _Flow, block: ImplBlock, repair: GateRepair | None
    ) -> tuple[int, int] | None:
        """Measure the staged edits, then preserve and reset (never raises)."""
        measured = None
        try:
            stage_cycle(self.worktree, flow.baseline.review_artifacts)
            measured = staged_totals(self.worktree, flow.base)
        except (subprocess.CalledProcessError, OSError):
            _log.warning(
                "codex impl: could not measure the refused turn", exc_info=True
            )
        self.preserve(flow, block, repair)
        return measured

    def preserve(
        self, flow: _Flow, block: ImplBlock, repair: GateRepair | None
    ) -> CycleRestore | None:
        """Pin the tree's edits under a ref and reset it (never raises).

        ``None`` means the tree held no edits. A leftover merge is aborted then.
        """
        restored = preserve_and_reset(
            self.worktree,
            review_artifacts=flow.baseline.review_artifacts,
            ticket=self.task.ticket_id,
            client=self.client.name,
            cycle=_CYCLE,
            reason=block.reason,
            provenance=functools.partial(self._seed, block, flow, repair),
        )
        if restored is None:
            abort_leftover_merge(self.worktree)
        return restored

    @staticmethod
    def _seed(
        block: ImplBlock, flow: _Flow, repair: GateRepair | None
    ) -> ProvenanceSeed:
        """The refusal's provenance seed (RFC 0024 D-I3); built inside the pin."""
        first = None
        record = RepairRecord()
        # The refusal's kind after any repair turn: ``block`` is retyped
        # REPAIR_FAILED, the repair's own verdict keeps the real kind.
        verdict = block if repair is None or repair.block is None else repair.block
        if repair is not None:
            first = refusal_record(
                repair.first_refusal.kind,
                repair.first_refusal.reason,
                repair.first_refusal.details,
            )
            record = RepairRecord(attempted=True, outcome=repair.outcome.value)
        return ProvenanceSeed(
            stage="impl",
            base=flow.base,
            plan_digest=digest_plan_text(flow.pre.plan_text),
            fence=fence_allowlist(flow, merge_files(flow)),
            kind=block.kind,
            diagnostics=block.details,
            first_refusal=first,
            repair=record,
            final_kind=verdict.kind,
            merge_head=merge_head(flow),
        )

    # -- steps --------------------------------------------------------------

    def prompt(
        self,
        plan_text: str | None,
        allowed_files: frozenset[str] | None,
        resume_note: str | None,
        merge_note: str | None,
    ) -> str | ImplBlock:
        """The rendered prompt, or a ``plan_missing_context`` block."""
        docs_root = command_docs_root(IMPL_DOCS)
        if docs_root is None:
            return ImplBlock(
                PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                "cw's command-doc tree (packaged cw/data/commands or the cw "
                "source checkout's .claude/commands) is not available",
            )
        try:
            return render_impl_prompt(
                task=self.task,
                worktree=self.worktree,
                docs_root=docs_root,
                client_name=self.client.name,
                github=tickets_on_github(self.client),
                claimed_ids=claimed_ids(self.task),
                plan_text=plan_text,
                allowed_files=allowed_files,
                resume_note=resume_note,
                merge_note=merge_note,
                bindings_block=bindings_block_for(
                    self.client,
                    Harness.CODEX,
                    self.task.ticket_id,
                    stage=Stage.IMPL,
                ),
            )
        except RenderError as exc:
            return ImplBlock(
                PLAN_MISSING_CONTEXT_BLOCKER_REASON, f"render failed: {exc}"
            )
        except LedgerUntrustedError as exc:
            return ImplBlock(
                IMPL_FAILED, f"{PLAN_OBLIGATIONS_UNREADABLE}: {exc.reason}"
            )

    def turn(self, prompt: str, scratch: Path) -> CodexRunResult:
        """Launch the one write-capable IMPL turn in the worktree, with no timeout."""
        schema = scratch / _SCHEMA_NAME
        schema.write_text(json.dumps(IMPL_TURN_SCHEMA), encoding="utf-8")
        argv = build_codex_exec_argv(
            schema_path=schema,
            output_path=scratch / _OUTPUT_NAME,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
        )
        require_impl_approval_argv(argv)
        return self.runner.run(self.worktree, argv, None, stdin=prompt)

    @staticmethod
    def turn_failure(run: CodexRunResult) -> ImplBlock | None:
        """A failed launch: usage limit, model capacity (both retryable) or error.

        The classification and its codex message come from the shared
        :func:`~cw.codex_review._classify_turn_failure` (#4171).
        """
        failed = _classify_turn_failure(run, label="IMPL")
        if failed is None:
            return None
        return ImplBlock(
            failed.reason, failed.details, retry_eligible=failed.retry_eligible
        )

    def head_block(self, flow: _Flow) -> ImplBlock | None:
        """Refuse a turn that moved HEAD before cw could stage its changes."""
        try:
            head = git_output(["rev-parse", "HEAD"], cwd=self.worktree).strip()
        except (subprocess.CalledProcessError, OSError) as exc:
            return ImplBlock(
                IMPL_FAILED,
                "cw could not verify HEAD after the IMPL turn; no commit or push "
                f"was attempted: {redact_and_cap(str(exc))}",
            )
        if head == flow.baseline.head_sha:
            return None
        # A model-created commit (or any other HEAD movement) cannot be safely
        # restored by the cycle ref; preserve the non-restorable staged-set breach
        # wording and leave the branch for operator inspection.
        breach = staged_set_breach(
            frozenset({"HEAD"}),
            frozenset(),
            _CYCLE,
            start_head=flow.baseline.head_sha,
        )
        return fence_block(breach)


def _record_posts(
    run: _Run, parsed: ImplTurn | ImplTurnFailure, *, failed: bool
) -> None:
    """Put the turn's post report in the run's log.

    A turn that failed after posting still posted, so whatever report its document
    holds counts. Only a turn that ran to a parsed result was expected to post.
    """
    report = parsed.report
    if failed or isinstance(parsed, ImplTurnFailure):
        run.posts.add(report.posted_comment_ids, report.post_failure_reason)
        return
    run.posts.report(
        report.posted_comment_ids,
        report.post_failure_reason,
        label="IMPL",
        expected=True,
    )


def _run_turn(run: _Run, flow: _Flow, scratch: Path) -> AutoDevResult:
    """Step 3: launch the turn, parse it, and hand a completing turn on."""
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_IMPL_STARTED,
        prev_stage=STAGE_PLAN_REVIEWED,
    )
    pinned = pin_plan(run.worktree)
    try:
        turn = run.turn(flow.pre.prompt, scratch)
    finally:
        # Even a turn that raised must not leave an edited plan behind (#3920).
        plan_block = restore_plan(run.worktree, pinned, flow.tokens)
    ingest_pending(
        run.worktree,
        client=run.client,
        ticket_id=run.task.ticket_id,
        allow_fetch=True,
    )
    turn_block = run.turn_failure(turn)
    parsed = parse_impl_turn(turn.output_file_content)
    _record_posts(run, parsed, failed=turn_block is not None)
    head_block = run.head_block(flow)
    if head_block is not None:
        return run.blocked(head_block)
    failed = plan_block or turn_block
    if failed is not None:
        return run.refused(failed, flow)
    if isinstance(parsed, ImplTurnFailure):
        block = ImplBlock(parsed.reason, parsed.details)
        return run.refused(block, flow)
    early = early_stamp(run, flow.pre, parsed.payload)
    if isinstance(early, ImplBlock):
        return run.refused(early, flow)
    return (
        run.pass_through(early, flow)
        if early.status == IMPL_BLOCKED
        else _after_turn(run, flow, parsed.payload, scratch)
    )


def _advance(run: _Run, pre: _Pre) -> AutoDevResult:
    """The ``advance`` disposition: no turn, no gates; push HEAD and stamp from git.

    Reached only when HEAD itself carries the ``impl-complete`` trailer, so a
    gated run already declared the tip complete.
    """
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_IMPL_STARTED,
        prev_stage=STAGE_PLAN_REVIEWED,
    )
    pushed = _push(run)
    if pushed is not None:
        return run.blocked(pushed)
    return finish(run, pre, [], advance_payload(pre.facts))


def _impl(run: _Run, scratch: Path) -> AutoDevResult:
    """The whole flow: pre-turn, baseline, the turn and everything after it."""
    pre = _prepare(run)
    if isinstance(pre, ImplBlock):
        return run.blocked(pre)
    if pre.resume is not None and pre.resume.disposition is Disposition.ADVANCE:
        return _advance(run, pre)
    flow = _start(run, pre)
    if isinstance(flow, ImplBlock):
        return run.blocked(flow)
    return run_with_reapply(run, flow, scratch, _run_turn)


def _execute(run: _Run) -> None:
    """Run the flow, complete through the door, then emit ``session.completed``."""
    scratch = _codex_scratch_dir(uuid.uuid4().hex)
    try:
        result = run.posts.stamp(_impl(run, scratch))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    payload = with_usage_friction(result.model_dump(mode="json"), run.usage)
    try:
        complete_session_through_door(run.sid, payload, usage=run.usage)
    except STAGE_FAULTS:
        # A pushed IMPL commit must not be stranded by a transient completion
        # failure. The door is idempotent: a retry either writes the result or
        # observes the first write and still completes the session.
        _log.warning(
            "codex impl: retrying completion after post-push failure "
            "session=%s ticket=%s",
            run.sid,
            run.task.ticket_id,
            exc_info=True,
        )
        complete_session_through_door(run.sid, payload, usage=run.usage)
    record_event_best_effort(
        OrchestratorEventType.SESSION_COMPLETED,
        {
            "session_id": run.sid,
            "ticket_id": run.task.ticket_id,
            "session_name": run.sess_name,
        },
        run.task.ticket_id,
    )


def run_impl_stage_and_complete(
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
    """Run the codex IMPL stage for *task* and complete session *sid*.

    *model* and *reasoning_effort* are the IMPL stage's resolved
    ``StageExecutorConfig`` values. cw passes no ``--sandbox`` (#4253), so no
    sandbox setting is read, and no timeout is read.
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
    )
    run_guarded_stage(
        client_name=client.name,
        task=task,
        worktree=worktree,
        sid=sid,
        stage_reached=STAGE2_IMPL,
        body=lambda: _execute(run),
        usage=usage,
        decorate=run.posts.stamp,
    )


__all__ = ["run_impl_stage_and_complete"]
