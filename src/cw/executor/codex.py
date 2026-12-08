"""CodexExecutor — detached ``cw codex run`` PLAN/REVIEW backend (#1236, #3060)."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Any

from cw.auto_dev_result import AutoDevResult
from cw.bindings_block import bindings_block_for
from cw.codex_review import make_codex_blocked
from cw.codex_runner import (
    RealCodexJobRunner,
    build_codex_run_argv,
    build_codex_run_env,
)
from cw.codex_stage_completion import stamp_session_id_on_running_task
from cw.executor._capabilities import CODEX_CAPABILITIES
from cw.executor._preflight import park_if_unmet
from cw.executor.core import (
    CODEX_NOT_FOUND,
    FireAndForgetRunner,
    _PreflightOK,
    _spawn_fire_and_forget,
    purpose_for_stage,
)
from cw.models import SessionOrigin, Stage, resolve_base_branch
from cw.models.bindings import Harness
from cw.native_daemon import get_native_daemon_client
from cw.opencode_runner import stage_entry_marker
from cw.spawn import _write_hook_context

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import (
        ClientConfig,
        Session,
        StageExecutorConfig,
        TicketTask,
    )
    from cw.models.capabilities import HarnessCapabilities
    from cw.native_daemon import NativeDaemonClient

#: Stages a codex executor runs (#3054). REVIEW, PLAN (#3060), IMPL (#3061) and
#: FINALIZE (#3062) have executors. The pre-flight reads ``CODEX_CAPABILITIES``
#: (pinned equal to this set by tests/test_executor_capabilities.py), so a
#: stage not listed here (HARDEN) parks ``stage_unsupported`` (RFC 0019 H2).
CODEX_SUPPORTED_STAGES: frozenset[Stage] = frozenset(
    {Stage.REVIEW, Stage.PLAN, Stage.IMPL, Stage.FINALIZE}
)


def _codex_preflight(
    *,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    stage: Stage,
    sess: Session,
    wall_clock_budget_seconds: int | None,
    daemon: NativeDaemonClient,
) -> AutoDevResult | _PreflightOK:
    """Run CodexExecutor pre-flight; resolve the ``cw codex run`` launch.

    #2280: CodexExecutor never reaches either of ``_write_hook_context``'s
    other two call sites (both are Claude-session spawns), so without this call
    a codex-review attempt never gets a cw-context.json -- and with it, never
    gets a ``prior_attempts_summary`` on retry. ``write_stop_hook=False``:
    there is no Claude turn loop here to signal-stop. Called first so even a
    stage pre-flight or CODEX_NOT_FOUND park is covered; the codex PLAN turn
    also reads its ``queue_metadata`` from that file (#3060).

    Every park carries the entry marker of *stage* (``stage_entry_marker``),
    never the REVIEW default: dispatch walks ``task.stage`` forward on a
    later-stage sentinel, so a ``stage3_review`` label on a PLAN or IMPL park
    would advance the row (#3060 R8).

    On success, stamps the session id onto the still-RUNNING dev-queue row
    *before* the launch (#1727 R1): ``cw codex run`` re-finds its task by
    ``(ticket_id, session_id)``, and dispatch's own stamp lands only after
    spawn() returns. Deliberately narrower than dispatch's post-spawn stamp --
    session_id only, not the error-counter reset or stage_base_ref -- so
    backoff semantics keep a single owner.
    """
    _write_hook_context(
        worktree,
        session_id=sess.id,
        session_name=sess.name,
        client=client.name,
        purpose=sess.purpose.value,
        ticket_id=task.ticket_id,
        origin=SessionOrigin.DAEMON,
        task=task,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        default_branch=client.default_branch,
        base_branch=resolve_base_branch(client, task),
        workspace_path=client.workspace_path,
        lane=task.lane,
        merge_gate_ignore_paths=client.merge_gate_ignore_paths,
        merge_gate_enabled=client.merge_gate_enabled,
        review_config=client.review,
        # IMPL and FINALIZE get the ticket in their prompt and have no network,
        # so the stamped block must not tell them to fetch it (#4118).
        bindings_block=bindings_block_for(
            client,
            Harness.CODEX,
            task.ticket_id,
            ticket_injected=stage in (Stage.IMPL, Stage.FINALIZE),
        ),
        write_stop_hook=False,
        daemon=daemon,
    )
    blocked = park_if_unmet(
        CODEX_CAPABILITIES,
        task=task,
        client=client,
        stage=stage,
        worktree=worktree,
        blocked=make_codex_blocked,
    )
    if blocked is not None:
        return blocked
    if shutil.which("codex") is None:
        return make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=CODEX_NOT_FOUND,
            stage_reached=stage_entry_marker(stage.value),
        )
    stamp_session_id_on_running_task(
        client_name=client.name,
        ticket_id=task.ticket_id,
        session_id=sess.id,
        created_at=task.created_at,
    )
    return _PreflightOK(
        argv=build_codex_run_argv(
            ticket_id=task.ticket_id,
            session_id=sess.id,
            wall_clock_budget_seconds=wall_clock_budget_seconds,
            stage=stage.value,
        ),
        env=build_codex_run_env(worktree),
    )


class CodexExecutor:
    """StageExecutor backed by a detached ``cw codex run`` subprocess (#2388).

    Serves the stages in ``CODEX_SUPPORTED_STAGES`` (PLAN, IMPL, REVIEW and
    FINALIZE): the stage pre-flight parks any other stage as
    ``stage_unsupported`` (RFC 0019 H2), and pre-flight blocks with
    ``CODEX_NOT_FOUND`` when the codex binary is absent.

    spawn() is non-blocking on the launch path: after synchronous pre-flight
    checks, it launches ``cw codex run`` via ``RealCodexJobRunner.launch``
    (Popen in its own session, no wait), records a ``Session.local_liveness``
    handle (PID + start-time, ``backend="codex"``), leaves the session ACTIVE,
    and returns the sid immediately. The subprocess runs the per-reviewer-role
    ``codex exec`` loop and fix loop (the ``cw codex run`` driver), posts the
    consolidated verdict, and completes the session itself through the door
    (``emit_result_locked``, source=EXECUTOR_DIRECT — RFC 0012 A2, #1458) —
    the sole normal completion path, which survives a serve restart. If the
    process dies without completing, reconcile/local's codex branch (A1,
    #2387) applies its audited clean-requeue-or-park gate.

    Pre-flight failures stay synchronous: they persist a blocked result via
    the door, mark the session COMPLETED, and emit SESSION_COMPLETED before
    returning — the launch never happens. The shared skeleton lives in
    ``cw.executor.core._spawn_fire_and_forget`` (#2369).
    """

    def __init__(
        self,
        *,
        config: StageExecutorConfig,
        runner: FireAndForgetRunner | None = None,
        native_daemon: NativeDaemonClient | None = None,
    ) -> None:
        self._config = config
        # Mirrors ClaudeNativeExecutor.native_daemon (#2077): threaded into
        # _write_hook_context so its DAEMON-conflict branch can corroborate a
        # prior session's liveness against the caller's own daemon client.
        self._native_daemon = native_daemon
        self._runner: FireAndForgetRunner = (
            runner if runner is not None else RealCodexJobRunner()
        )

    def capabilities(self) -> HarnessCapabilities:
        return CODEX_CAPABILITIES

    def spawn(
        self,
        *,
        stage: Stage,
        task: TicketTask,
        worktree: Path,
        client: ClientConfig,
        wall_clock_budget_seconds: int | None = None,
        parent: str | None = None,
    ) -> str:
        # parent is intentionally unused; codex has no parent-session concept.
        del parent
        daemon = self._native_daemon or get_native_daemon_client()

        def _blocked(*, reason: str, details: str) -> AutoDevResult:
            return make_codex_blocked(
                ticket_id=task.ticket_id,
                worktree=worktree,
                reason=reason,
                details=details,
                stage_reached=stage_entry_marker(stage.value),
            )

        return _spawn_fire_and_forget(
            task=task,
            worktree=worktree,
            client=client,
            stage=stage,
            executor_name="codex",
            preflight_fn=lambda sess: _codex_preflight(
                task=task,
                worktree=worktree,
                client=client,
                stage=stage,
                sess=sess,
                wall_clock_budget_seconds=wall_clock_budget_seconds,
                daemon=daemon,
            ),
            blocked_ctor=_blocked,
            runner=self._runner,
            purpose=purpose_for_stage(stage),
        )

    def stage_sentinel_schema(self, _stage: Stage) -> dict[str, Any]:
        return AutoDevResult.model_json_schema()
