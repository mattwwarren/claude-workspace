"""Codex CLI capability check for cw doctor (#1238).

Maps the shared ``codex --version`` probe onto one ``codex-capability`` result.
Leaf module -- no cross-``doctor`` dependencies.
"""

from __future__ import annotations

from cw.doctor._shared import CheckResult
from cw.executor import (
    CODEX_NOT_FOUND,
    CODEX_VERSION_PROBE_TIMEOUT,
    CODEX_VERSION_UNKNOWN,
    codex_capability_diagnosis,
)


def _check_codex_capability() -> CheckResult:
    """Report codex CLI capability via the shared probe (#1238).

    Thin mapping over ``cw.executor.codex_capability_diagnosis`` — no subprocess
    logic here. Binary absent → FAIL with an install hint; ``--version`` timed
    out → WARN naming a slow/hung binary and the requeue recovery (#2908);
    present but ``--version`` otherwise unconfirmed → WARN with a remediation
    hint (these diagnoses also drive dispatch's pre-spawn capability gate to
    park codex-backed tasks, so the WARN needs an actionable next step, not
    just the raw failure detail); capable → OK with the version line as the diagnostics
    record (the ``detail`` field itself is the persisted diagnostic).
    """
    probe = codex_capability_diagnosis()
    if probe.diagnosis == CODEX_NOT_FOUND:
        return CheckResult(
            "codex-capability",
            ok=False,
            detail=f"{probe.detail} — install via npm install -g @openai/codex",
        )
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
