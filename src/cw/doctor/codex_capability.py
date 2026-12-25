"""Codex CLI capability check for cw doctor (#1238, #4566).

Maps the shared ``codex --version`` probe onto one ``codex-capability`` result.
A missing binary fails only when a configured lane routes to Codex: a live
stage whose executor backend is ``codex``, or a clean-mode confirm round that
resolves to ``codex``. The outbox courier (``cw.outbox_drain``) is a
client-level posting path, not a lane route, and is not counted.

Leaf module -- no cross-``doctor`` dependencies.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.doctor._shared import CheckResult
from cw.executor import (
    CODEX_NOT_FOUND,
    CODEX_VERSION_PROBE_TIMEOUT,
    CODEX_VERSION_UNKNOWN,
    codex_capability_diagnosis,
    resolve_executor_config,
    resolve_pipeline_stages,
)
from cw.models import CODEX_BACKEND, Stage, TicketTask
from cw.review_convergence import clean_mode_supported, resolve_confirm_backend

if TYPE_CHECKING:
    from cw.models import ClientConfig

_CONFIRM_ROUTE = "review confirm"


def _confirms_on_codex(
    task: TicketTask, client: ClientConfig, stages: list[Stage]
) -> bool:
    """True when the lane's clean-mode confirm round resolves to codex."""
    if not client.review.is_clean or Stage.REVIEW not in stages:
        return False
    loop = resolve_executor_config(Stage.REVIEW, task, client).backend
    confirm = resolve_confirm_backend(client.review.confirm_backend, loop)
    return clean_mode_supported(loop) and confirm.name == CODEX_BACKEND


def _codex_routes(clients: dict[str, ClientConfig]) -> list[str]:
    """Each lane that runs on codex, as ``client/lane (stage, ...)``."""
    routes: list[str] = []
    for name, client in clients.items():
        for lane in client.effective_lanes:
            # ticket_id="" is the documented "no associated ticket" sentinel.
            task = TicketTask(
                ticket_id="", client=name, lane=lane.name, stage=Stage.REVIEW
            )
            stages = resolve_pipeline_stages(task, client)
            uses = [
                stage.value
                for stage in stages
                if resolve_executor_config(stage, task, client).backend == CODEX_BACKEND
            ]
            if _confirms_on_codex(task, client, stages):
                uses.append(_CONFIRM_ROUTE)
            if uses:
                routes.append(f"{name}/{lane.name} ({', '.join(uses)})")
    return routes


def _missing_binary_result(
    probe_detail: str, clients: dict[str, ClientConfig]
) -> CheckResult:
    """FAIL naming the lanes that need codex, or OK when none does (#4566)."""
    routes = _codex_routes(clients)
    if not routes:
        return CheckResult(
            "codex-capability",
            ok=True,
            detail=f"{probe_detail}; not required: no configured lane routes to Codex",
        )
    return CheckResult(
        "codex-capability",
        ok=False,
        detail=(
            f"{probe_detail} — required by {', '.join(routes)};"
            " install via npm install -g @openai/codex"
        ),
    )


def _check_codex_capability(clients: dict[str, ClientConfig]) -> CheckResult:
    """Report codex CLI capability via the shared probe (#1238).

    Thin mapping over ``cw.executor.codex_capability_diagnosis`` — no subprocess
    logic here. Binary absent → FAIL with an install hint when a lane in
    *clients* routes to codex, else OK (#4566); ``--version`` timed out → WARN
    naming a slow/hung binary and the requeue recovery (#2908); present but
    ``--version`` otherwise unconfirmed → WARN with a remediation hint (these
    diagnoses also drive dispatch's pre-spawn capability gate to park
    codex-backed tasks, so the WARN needs an actionable next step, not just the
    raw failure detail); capable → OK with the version line as the diagnostics
    record (the ``detail`` field itself is the persisted diagnostic).
    """
    probe = codex_capability_diagnosis()
    if probe.diagnosis == CODEX_NOT_FOUND:
        return _missing_binary_result(probe.detail, clients)
    if probe.diagnosis == CODEX_VERSION_PROBE_TIMEOUT:
        return CheckResult(
            "codex-capability",
            ok=True,
            warn=True,
            detail=(
                f"{probe.detail} — `codex --version` is slow or hung "
                "(shell wrapper? load?); time it manually, then "
                "`cw dev-queue requeue` any ticket parked as "
                f"{CODEX_VERSION_PROBE_TIMEOUT}"
            ),
        )
    if probe.diagnosis == CODEX_VERSION_UNKNOWN:
        return CheckResult(
            "codex-capability",
            ok=True,
            warn=True,
            detail=f"{probe.detail} — re-run `codex --version` to diagnose"
            " (PATH, permissions, network)",
        )
    return CheckResult("codex-capability", ok=True, warn=False, detail=probe.detail)
