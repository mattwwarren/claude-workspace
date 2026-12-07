"""Apply a worker profile at claude-native worker spawn (RFC 0022 P3, #4106).

:func:`worker_profile_args` is called from both spawn chokepoints
(:func:`cw.spawn.spawn_create_impl` and :func:`cw.session._resume_spawn_args`),
so the initial spawn and a daemon resume cannot drift. For an opted-in client
or lane it returns three single tokens::

    --mcp-config=<state_dir>/worker-profile/<client>/<file>
    --strict-mcp-config
    --settings={"outputStyle": "default"}

``--mcp-config`` is variadic in ``claude``, so the ``=`` form is required
(#733). ``<file>`` is ``client.mcp.json`` for the client's block or
``lane.<quoted lane>.mcp.json`` for a lane's own block: one fixed file per
scope, replaced in place.

No spawn ever fails or parks because of the profile (D-P4). An unresolved name
is omitted and reported; an unresolved tickets route, a managed MCP config,
``CLAUDE_CONFIG_DIR``, a write failure or any unexpected error leaves the argv
exactly as it is without a profile. Each call emits at most one WARNING (the
single report); a successful narrowing logs the server names at DEBUG.
``cw doctor`` calls :func:`evaluate_worker_profile` read-only and prints the
same report body.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

from cw.atomic import atomic_write_text
from cw.claude_mcp_sources import PLUGIN_NO_SERVER, select_claude_mcp_servers
from cw.config import state_dir
from cw.models import SessionPurpose
from cw.models.bindings import Harness
from cw.ticket_snapshot._refresh import is_github
from cw.worker_profile import effective_worker_profile, resolve_worker_profile

if TYPE_CHECKING:
    from cw.claude_mcp_sources import McpSelection
    from cw.models import ClientConfig

_log = logging.getLogger(__name__)

#: Enterprise managed MCP configs; ``--strict-mcp-config`` is refused when one
#: exists, so the spawn is not narrowed.
_MANAGED_MCP_PATHS: Final[tuple[Path, ...]] = (
    Path("/etc/claude-code/managed-mcp.json"),
    Path("/Library/Application Support/ClaudeCode/managed-mcp.json"),
)
_CONFIG_DIR_ENV: Final = "CLAUDE_CONFIG_DIR"
_PROFILE_DIRNAME: Final = "worker-profile"
_DIR_MODE: Final = 0o700
_CLIENT_FILE: Final = "client.mcp.json"
_LANE_FILE: Final = "lane.{lane}.mcp.json"
_SERVERS_KEY: Final = "mcpServers"
_STRICT_FLAG: Final = "--strict-mcp-config"
#: The worker's ``--settings`` payload. One dict so P4 (#4107) can add keys to
#: the same token.
WORKER_SETTINGS: Final[dict[str, object]] = {"outputStyle": "default"}

_NOT_APPLIED: Final = "profile not applied: "
_TICKETS_UNRESOLVED: Final = "tickets unresolved"
_NO_CLAUDE_NATIVE: Final = "no claude-native entry in the profile's mcp map"
_TRACKER_ROUTE: Final = (
    "tickets route unresolved: no `bindings.tickets` and the project tracker is"
    " not github-issues"
)


@dataclass(frozen=True)
class ProfileScope:
    """Where a profile's config file lives and how the report names it."""

    label: str  # "<client>" or "<client>/<lane>"
    relpath: Path  # "<client>/client.mcp.json" or "<client>/lane.<quoted>.mcp.json"


@dataclass(frozen=True)
class ProfileEvaluation:
    """A read-only evaluation of one scope's profile.

    ``servers`` is ``None`` when the spawn must not be narrowed. ``report`` is
    the single report body, or ``None`` when there is nothing to report.
    ``error`` is an exception caught during evaluation; it is not logged here.
    """

    scope: ProfileScope
    servers: dict[str, object] | None
    report: str | None
    unresolved: tuple[tuple[str, str], ...] = ()
    error: Exception | None = None


def worker_profile_scope(client: ClientConfig, lane: str | None) -> ProfileScope:
    """The scope of the effective block: the lane's own, else the client's."""
    for declared in client.lanes:
        if declared.name == lane and declared.worker_profile is not None:
            name = _LANE_FILE.format(lane=quote(lane, safe=""))
            return ProfileScope(f"{client.name}/{lane}", Path(client.name) / name)
    return ProfileScope(client.name, Path(client.name) / _CLIENT_FILE)


def _report_body(cause: str | None, unresolved: tuple[tuple[str, str], ...]) -> str:
    """The one report body: ``omitted unresolved: …`` or ``profile not applied: …``."""
    names = ", ".join(f"{name} ({reason})" for name, reason in unresolved)
    if cause is None:
        return f"omitted unresolved: {names}"
    body = _NOT_APPLIED + cause
    return f"{body}; unresolved: {names}" if unresolved else body


def _host_override() -> str | None:
    """A host setting that rules narrowing out, as a report cause, or ``None``."""
    if os.environ.get(_CONFIG_DIR_ENV):
        return f"{_CONFIG_DIR_ENV} is set"
    for path in _MANAGED_MCP_PATHS:
        if path.exists():
            return f"managed MCP config at {path}"
    return None


def _tickets_cause(
    client: ClientConfig, selection: McpSelection
) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """``(cause, unresolved)``: the not-applied cause for tickets, if any."""
    unresolved = selection.unresolved
    tickets = client.bindings.tickets
    if tickets is None:
        return (None if is_github(client) else _TRACKER_ROUTE), unresolved
    realization = tickets.realization(Harness.CLAUDE_NATIVE)
    if realization is None:
        return None, unresolved
    if realization.server is not None:
        missing = realization.server not in selection.servers
        return (_TICKETS_UNRESOLVED if missing else None), unresolved
    plugin_id = realization.plugin_id
    if plugin_id is None or plugin_id not in selection.incomplete_plugins:
        return None, unresolved
    if all(name != plugin_id for name, _ in unresolved):
        unresolved = (*unresolved, (plugin_id, PLUGIN_NO_SERVER))
    return _TICKETS_UNRESOLVED, unresolved


def _evaluate(
    client: ClientConfig, lane: str | None, scope: ProfileScope, cwd: Path
) -> ProfileEvaluation:
    host = _host_override()
    if host is not None:
        return ProfileEvaluation(scope, None, _report_body(host, ()))
    tickets = client.bindings.tickets
    if (
        tickets is not None
        and tickets.cli is None
        and tickets.realization(Harness.CLAUDE_NATIVE) is None
    ):
        return ProfileEvaluation(scope, None, _report_body(_NO_CLAUDE_NATIVE, ()))
    resolved = resolve_worker_profile(client, lane, Harness.CLAUDE_NATIVE)
    servers = () if resolved is None else resolved.mcp_servers
    plugins = () if resolved is None else resolved.plugins
    root = client.repo_path or client.workspace_path
    selection = select_claude_mcp_servers(
        servers, plugins, cwd=cwd, project_root=root.resolve()
    )
    cause, unresolved = _tickets_cause(client, selection)
    if cause is not None:
        return ProfileEvaluation(
            scope, None, _report_body(cause, unresolved), unresolved
        )
    report = _report_body(None, unresolved) if unresolved else None
    return ProfileEvaluation(scope, selection.servers, report, unresolved)


def evaluate_worker_profile(
    client: ClientConfig, lane: str | None, *, cwd: Path
) -> ProfileEvaluation | None:
    """Evaluate *lane*'s profile read-only; ``None`` when there is no profile.

    Writes nothing and logs nothing. Never raises: an unexpected error gives
    ``servers=None``, the ``unexpected <ExceptionType>`` body and ``error``.
    """
    if effective_worker_profile(client, lane) is None:
        return None
    scope = worker_profile_scope(client, lane)
    try:
        return _evaluate(client, lane, scope, cwd)
    except Exception as exc:  # noqa: BLE001 — a spawn must never fail on the profile; the caller logs exc with exc_info (paired test: test_unexpected_error_is_reported_and_does_not_raise)
        body = _report_body(f"unexpected {type(exc).__name__}", ())
        return ProfileEvaluation(scope, None, body, error=exc)


def _write_config(path: Path, servers: dict[str, object]) -> None:
    """Write *servers* to *path* (0600) under 0700 ``worker-profile/<client>/``."""
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        directory.chmod(_DIR_MODE)
    atomic_write_text(path, json.dumps({_SERVERS_KEY: servers}, indent=2) + "\n")


def _narrow(
    evaluation: ProfileEvaluation, servers: dict[str, object]
) -> tuple[list[str], str | None, Exception | None]:
    """Write the scope file: ``(args, report, error)``; never raises."""
    path = state_dir() / _PROFILE_DIRNAME / evaluation.scope.relpath
    try:
        _write_config(path, servers)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        cause = f"could not write {path} ({reason})"
        return [], _report_body(cause, evaluation.unresolved), None
    except Exception as exc:  # noqa: BLE001 — a spawn must never fail on the profile; logged with exc_info on the single report (paired test: test_unexpected_error_is_reported_and_does_not_raise)
        cause = f"unexpected {type(exc).__name__}"
        return [], _report_body(cause, evaluation.unresolved), exc
    args = [
        f"--mcp-config={path}",
        _STRICT_FLAG,
        f"--settings={json.dumps(WORKER_SETTINGS)}",
    ]
    return args, evaluation.report, None


def worker_profile_args(
    client: ClientConfig,
    *,
    lane: str | None,
    cwd: Path,
    purpose: SessionPurpose,
    orchestrator: bool,
) -> list[str]:
    """The profile's argv tokens for a claude-native worker spawn, or ``[]``.

    ``[]`` for an orchestrator, an ``ORCHESTRATE`` purpose (the lane-binding
    spawn), no profile, or any reason the spawn is not narrowed. Never raises.
    """
    if orchestrator or purpose is SessionPurpose.ORCHESTRATE:
        return []
    evaluation = evaluate_worker_profile(client, lane, cwd=cwd)
    if evaluation is None:
        return []
    args: list[str] = []
    report, error = evaluation.report, evaluation.error
    if evaluation.servers is not None:
        args, report, error = _narrow(evaluation, evaluation.servers)
    label = evaluation.scope.label
    if report is not None:
        _log.warning("worker profile %s: %s", label, report, exc_info=error)
    if args and evaluation.servers is not None:
        names = ", ".join(evaluation.servers) or "(none)"
        _log.debug("worker profile %s: narrowed to MCP servers: %s", label, names)
    return args
