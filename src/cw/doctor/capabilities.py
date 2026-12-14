"""``harness-capabilities`` doctor check (RFC 0019 H1 #3708, H2b #3744).

One result per (client, lane, backend): the stages the lane routes to that
backend, next to what the backend declares, plus whether the backend reaches
the tickets binding. It absorbs the retired ``tracker-mcp`` check (#3055) and
never probes the host beyond the in-process config reads the dispatch tick
makes, never resolves an executor (which raises on an unknown backend).

Severity (R8):

* **FAIL** when a routed stage is undeclared (``first_unmet`` returns
  ``stage_unsupported``; every stage of an unrecognized backend), or when the
  client opted in (``bindings.tickets.preflight.enabled``) and the shared
  :func:`cw.dispatch.claim.preflight_reach.assess_binding` yields a park for a
  routed stage that needs the binding (``binding_unreachable``,
  ``binding_unbound``, ``binding_tool_missing``): the tick would park the row.
* Otherwise ``ok=True, warn=False``. A skipped or unreadable read, and the
  claude-native ``enabledPlugins`` read that needs a ticket branch doctor does
  not have, render ``unknown``, never ``missing`` (#3306).

The binding read is :func:`cw.binding_probe.probe_binding` (#3309), rooted at
``repo_path or workspace_path``. Every reachable, unreachable and unknown
detail keeps the declared-only caveat (#3307).

A lane with a resolved worker profile (RFC 0022 P2, #4105) gets a profile
clause appended to its row: which profile categories the harness can narrow,
and any extras it cannot honour. On a harness whose MCP narrowing is
``NARROWABLE``, the clause also carries the spawn's report (RFC 0022 P3,
#4106): :func:`cw.worker_profile_launch.evaluate_worker_profile` runs
read-only from the main checkout, writes nothing, and its report body names
each omitted name or says ``profile not applied`` with the cause. The clause
never changes ``ok`` or ``warn``; no profile means no clause.

A failed read of the operator settings the spawn narrows from (RFC 0022 P4)
counts skills as not narrowed and names the file and reason in the clause. The
severity is unchanged.

Leaf module: imports only ``cw.doctor._shared`` from the doctor package (R18:
no cross-doctor imports).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cw.binding_tools import ToolState
from cw.dispatch.claim.preflight_reach import (
    Assessment,
    ReachReader,
    ReachState,
    assess_binding,
)
from cw.doctor._shared import CheckResult
from cw.executor import resolve_executor_config, resolve_pipeline_stages
from cw.executor._capabilities import declared_capabilities
from cw.models import TERMINAL_QUEUE_STATUSES, Stage, TicketTask
from cw.models.capabilities import ContextNarrowing, HarnessCapabilities, in_enum_order
from cw.stage_preflight import (
    BASE_SUPPORTING_HARNESSES,
    PreflightReason,
    SpawnFacts,
    first_unmet,
)
from cw.worker_profile import effective_worker_profile
from cw.worker_profile_launch import evaluate_worker_profile
from cw.worker_skill_settings import SourceReadFailure, read_operator_sources

if TYPE_CHECKING:
    from collections.abc import Iterable
    from enum import StrEnum

    from cw.binding_tools import ToolCheck
    from cw.dispatch.claim.preflight_reach import BindingHit
    from cw.models import ClientConfig

_log = logging.getLogger(__name__)

_CAVEAT = "static declaration; auth, env and headless load unverified"
_UNKNOWN_BACKEND = "unrecognized backend"
_UNVERIFIED = "auth, env and headless load unverified"
_DECLARED_ONLY = "declaration-only check; " + _UNVERIFIED
_BASE_BACKEND_DETAIL = (
    "live row(s) {tickets} carry a base_branch, but this lane routes"
    " {routes}; those backends do not deliver the base, so the stage"
    " pre-flight refuses such a spawn before any agent runs"
    " (base_unsupported_backend, or stage_unsupported first where the"
    " backend does not declare the stage). To proceed: route those stages"
    " to claude-native or codex, or re-add the ticket without a base_branch"
    " (RFC 0020 A1, S3b)."
)
_BRANCHLESS = (
    "claude-native reads enabledPlugins on the ticket branch, which doctor does"
    " not have"
)


def _task_backends(task: TicketTask, client: ClientConfig) -> dict[str, list[Stage]]:
    """Map each backend *task* routes to, to its stages in pipeline order."""
    grouped: dict[str, list[Stage]] = {}
    for stage in resolve_pipeline_stages(task, client):
        backend = resolve_executor_config(stage, task, client).backend
        grouped.setdefault(backend, []).append(stage)
    return grouped


def _lane_backends(client: ClientConfig, lane: str) -> dict[str, list[Stage]]:
    """Map each backend the lane routes to, to its stages in pipeline order."""
    # ticket_id="" is the documented "no associated ticket" sentinel.
    task = TicketTask(ticket_id="", client=client.name, lane=lane, stage=Stage.PLAN)
    return _task_backends(task, client)


def _names(members: Iterable[StrEnum]) -> str:
    """Render an enum-valued iterable as ``a, b`` in enum declaration order."""
    return ", ".join(m.value for m in in_enum_order(members))


def _sandbox(caps: HarnessCapabilities) -> str:
    if not caps.sandbox_modes:
        return "harness-managed"
    return _names(caps.sandbox_modes)


def _mismatch_note(routed: list[Stage], caps: HarnessCapabilities) -> str:
    """Plain-text note for routed stages the backend does not declare."""
    undeclared = [s for s in routed if s not in caps.stages]
    if not undeclared:
        return ""
    names = ", ".join(s.value for s in undeclared)
    declared = _names(caps.stages) or "none"
    return (
        f"; routes {names} to {caps.harness.value}, which declares {declared};"
        " the stage pre-flight parks such a spawn as stage_unsupported on"
        " local, opencode and codex (#3219)"
    )


def _undeclared(routed: list[Stage], caps: HarnessCapabilities) -> bool:
    """True when :func:`first_unmet` parks some routed stage as undeclared."""
    for stage in routed:
        facts = SpawnFacts(
            stage=stage,
            clean_review=False,
            engine_refusal=None,
            feedback=False,
            adopted=False,
        )
        unmet = first_unmet(caps, facts)
        if unmet is not None and unmet.reason is PreflightReason.STAGE_UNSUPPORTED:
            return True
    return False


def _tool_line(tools: ToolCheck | None) -> str:
    if tools is None or tools.state is ToolState.NOT_DECLARED:
        return ""
    if tools.state is ToolState.UNKNOWN:
        return f"; tools: unknown ({tools.reason})"
    where = f"enabled_tools in {tools.source}"
    if tools.missing:
        return f"; tools: missing {', '.join(tools.missing)} from {where}"
    return f"; tools: checked against {where}"


#: The tickets-binding clause of every state whose text carries no read.
_FIXED_REACH_TEXT: dict[ReachState, str] = {
    ReachState.NOT_NEEDED: "not needed (no routed stage needs the tickets binding)",
    ReachState.GITHUB: "not needed (GitHub tracker, reached through gh)",
    ReachState.TRACKER_UNSET: "unknown (MCP declaration not read: tracker is unset)",
    ReachState.NO_BRANCH: f"unknown ({_BRANCHLESS}; {_DECLARED_ONLY})",
}


def _reach_text(assessment: Assessment) -> str:
    """The tickets-binding clause for one backend's assessment."""
    state = assessment.state
    tool_line = _tool_line(assessment.tools)
    fixed = _FIXED_REACH_TEXT.get(state)
    if fixed is not None:
        return fixed + tool_line
    if state is ReachState.UNBOUND:
        return f"unbound ({assessment.detail})" + tool_line
    if state is ReachState.UNKNOWN:
        return f"unknown ({assessment.detail}; {_DECLARED_ONLY})" + tool_line
    if state is ReachState.UNREACHABLE:
        return (
            f"unreachable (absent or disabled in {assessment.source}:"
            f" {assessment.detail}; {_DECLARED_ONLY}){tool_line}"
        )
    text = f"reachable (declared in {assessment.source}; {_UNVERIFIED})"
    return text + tool_line


def _assess_lane(
    reader: ReachReader, backend: str, routed: list[Stage]
) -> tuple[Assessment, BindingHit | None]:
    """The backend's assessment over its routed stages, and its park, if any.

    A park on any routed stage is reported; otherwise the first routed stage
    that needs the binding, else the first routed stage.
    """
    assessments = [assess_binding(reader, backend, s, None) for s in routed]
    for assessment in assessments:
        if assessment.hit is not None:
            return assessment, assessment.hit
    needed = [a for a in assessments if a.state is not ReachState.NOT_NEEDED]
    return (needed or assessments)[0], None


_MCP_LABEL = "mcp servers"
_SKILLS_LABEL = "skills"
# RFC 0022 P2 (#4105) reports the declaration. P3 (#4106) adds the spawn's
# report on narrowable rows, re-evaluated here read-only; no spawn reads this
# clause.
_PROFILE_ABILITY = "declared ability to narrow, not a record of what the spawn narrows"
_MAIN_CHECKOUT = "checked from the main checkout"


def _profile_clause(
    client: ClientConfig, lane: str, backend: str, caps: HarnessCapabilities
) -> str:
    """The ``; profile ...`` clause for a lane whose profile resolves, else ``""``.

    The level is ``applied`` when neither category is ``NONE``, ``not supported``
    when both are, and otherwise names the ``NONE`` categories. Extras are named
    only where MCP is not ``NARROWABLE``, in configured order.
    """
    profile = effective_worker_profile(client, lane)
    if profile is None:
        return ""
    failure = _operator_read_failure(client, caps)
    pairs = (
        (_MCP_LABEL, caps.mcp_context_narrowing),
        (_SKILLS_LABEL, caps.skill_context_narrowing),
    )
    unnarrowed = [label for label, level in pairs if level is ContextNarrowing.NONE]
    if failure is not None and _SKILLS_LABEL not in unnarrowed:
        unnarrowed.append(_SKILLS_LABEL)
    if not unnarrowed:
        level_text = "profile applied"
    elif len(unnarrowed) == len(pairs):
        level_text = "profile not supported"
    else:
        level_text = f"profile partly applied (not narrowed: {', '.join(unnarrowed)})"
    failure_text = ""
    if failure is not None:
        failure_text = f"; settings read failed: {failure.source}: {failure.reason}"
    if caps.mcp_context_narrowing is ContextNarrowing.NARROWABLE:
        return _narrowable_clause(client, lane, level_text, failure_text)
    extras = [*profile.extra_mcp_servers, *profile.extra_plugins]
    extras_text = ""
    if extras:
        extras_text = (
            f"; extras {', '.join(extras)} not honoured on {backend} (ceiling)"
        )
    return f"; {level_text}{failure_text}{extras_text}; {_PROFILE_ABILITY}"


def _operator_read_failure(
    client: ClientConfig, caps: HarnessCapabilities
) -> SourceReadFailure | None:
    """The spawn's operator-settings read failure, when the skills half would narrow.

    Only a harness that can narrow skills is asked: the spawn reads these files
    only for claude-native, so any other harness has no read to fail.
    """
    if caps.skill_context_narrowing is not ContextNarrowing.NARROWABLE:
        return None
    sources = read_operator_sources(client.repo_path or client.workspace_path)
    return sources if isinstance(sources, SourceReadFailure) else None


def _narrowable_clause(
    client: ClientConfig, lane: str, level_text: str, failure_text: str
) -> str:
    """The clause for a narrowable row: the spawn's report body, if any.

    Evaluated read-only from the main checkout (``repo_path or
    workspace_path``); a branch with its own ``.mcp.json`` or settings can
    differ. A not-applied body replaces the level text.
    """
    root = client.repo_path or client.workspace_path
    evaluation = evaluate_worker_profile(client, lane, cwd=root)
    if evaluation is None or evaluation.report is None:
        return f"; {level_text}{failure_text}; {_PROFILE_ABILITY}"
    if evaluation.error is not None:
        _log.debug(
            "worker profile %s: evaluation failed",
            evaluation.scope.label,
            exc_info=evaluation.error,
        )
    head = "" if evaluation.servers is None else f"; {level_text}"
    return (
        f"{head}{failure_text}; {evaluation.report}; "
        f"{_MAIN_CHECKOUT}; {_PROFILE_ABILITY}"
    )


def _detail(backend: str, routed: list[Stage], caps: HarnessCapabilities | None) -> str:
    if caps is None:
        return f"{_UNKNOWN_BACKEND} {backend!r}: no declaration; {_CAVEAT}"
    routed_text = ", ".join(s.value for s in in_enum_order(routed))
    parts = [
        f"backend {backend}",
        f"routes {routed_text}",
        f"declares stages {_names(caps.stages) or 'none'}",
        f"skills {'yes' if caps.skills else 'no'}",
        f"subagents {'yes' if caps.subagents else 'no'}",
        f"clean-review {'yes' if caps.clean_mode_review else 'no'}",
        f"engine {'yes' if caps.review_engine else 'no'}",
        f"repair-entry {caps.repair_entry.value}",
        f"sandbox {_sandbox(caps)}",
        f"narrowing {caps.tool_narrowing.value}",
        f"usage {caps.usage_source.value}",
        f"probe {caps.binding_probe.value}",
    ]
    return "; ".join(parts) + _mismatch_note(routed, caps) + f"; {_CAVEAT}"


def _lane_result(
    client: ClientConfig,
    lane: str,
    backend: str,
    routed: list[Stage],
    reader: ReachReader,
) -> CheckResult:
    name = f"harness-capabilities/{client.name}/{lane}/{backend}"
    caps = declared_capabilities(backend)
    detail = _detail(backend, routed, caps)
    if caps is None:
        return CheckResult(name=name, ok=False, detail=detail, warn=False)
    assessment, hit = _assess_lane(reader, backend, routed)
    detail += f"; tickets binding {_reach_text(assessment)}"
    parks = hit is not None and client.tickets_preflight.enabled
    if hit is not None and parks:
        detail += f"; the dispatch tick parks such a row as {hit.reason.value}"
    detail += _profile_clause(client, lane, backend, caps)
    ok = not (_undeclared(routed, caps) or parks)
    return CheckResult(name=name, ok=ok, detail=detail, warn=False)


def _base_offender(backend: str) -> bool:
    """True when *backend* declares a harness that does not deliver a base.

    A backend with no declaration is not an offender here; the
    ``harness-capabilities`` check already fails it.
    """
    caps = declared_capabilities(backend)
    return caps is not None and caps.harness not in BASE_SUPPORTING_HARNESSES


def _check_base_backend(
    clients: dict[str, ClientConfig], tasks: Iterable[TicketTask]
) -> list[CheckResult]:
    """``base-backend/<client>/<lane>``: live rows whose base the lane cannot deliver.

    A live row (not terminal) with a non-null ``base_branch`` whose lane routes
    a stage to a backend that does not deliver the base would park at spawn
    (``base_unsupported_backend``). One FAIL per (client, lane) with at least
    one such offender, the offending ticket ids merged across that lane's rows.
    """
    offenders: dict[tuple[str, str], _BaseOffence] = {}
    for row in tasks:
        client = clients.get(row.client)
        if (
            client is None
            or row.base_branch is None
            or row.status in TERMINAL_QUEUE_STATUSES
        ):
            continue
        routes = {
            backend: stages
            for backend, stages in _task_backends(row, client).items()
            if _base_offender(backend)
        }
        if not routes:
            continue
        offence = offenders.setdefault((client.name, row.lane), _BaseOffence())
        offence.tickets.add(row.ticket_id)
        offence.routes.update(routes)
    return [
        CheckResult(
            f"base-backend/{client_name}/{lane}",
            ok=False,
            warn=False,
            detail=_BASE_BACKEND_DETAIL.format(
                tickets=", ".join(sorted(offence.tickets)),
                routes="; ".join(
                    f"{', '.join(s.value for s in stages)} to backend {backend}"
                    for backend, stages in offence.routes.items()
                ),
            ),
        )
        for (client_name, lane), offence in offenders.items()
    ]


@dataclass
class _BaseOffence:
    """The live rows and offending routes of one (client, lane)."""

    tickets: set[str] = field(default_factory=set)
    routes: dict[str, list[Stage]] = field(default_factory=dict)


def _check_harness_capabilities(clients: dict[str, ClientConfig]) -> list[CheckResult]:
    """Capabilities and tickets reach per (client, lane, backend). Never warns."""
    results: list[CheckResult] = []
    for client in clients.values():
        reader = ReachReader(client, client.repo_path or client.workspace_path)
        for lane in client.effective_lanes:
            results.extend(
                _lane_result(client, lane.name, backend, routed, reader)
                for backend, routed in _lane_backends(client, lane.name).items()
            )
    return results
