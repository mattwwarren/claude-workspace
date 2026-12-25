"""Codex CLI capability check for cw doctor (#1238, #4566).

Maps the shared ``codex --version`` probe onto one ``codex-capability`` result.
A missing binary fails only when a configured lane routes to Codex, as
``cw.executor.codex_routed_steps`` decides it.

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
    codex_routed_steps,
)
from cw.models import Stage, TicketTask

if TYPE_CHECKING:
    from cw.models import ClientConfig


def _codex_routes(clients: dict[str, ClientConfig]) -> list[str]:
    """Each lane that runs on codex, as ``client/lane (stage, ...)``."""
    routes: list[str] = []
    for name, client in clients.items():
        for lane in client.effective_lanes:
            # ticket_id="" is the documented "no associated ticket" sentinel.
            task = TicketTask(
                ticket_id="", client=name, lane=lane.name, stage=Stage.REVIEW
            )
            steps = codex_routed_steps(task, client)
            if steps:
                routes.append(f"{name}/{lane.name} ({', '.join(steps)})")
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
