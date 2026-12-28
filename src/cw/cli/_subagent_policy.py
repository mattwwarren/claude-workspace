"""Named-spawn policy for the ``cw agent-spawn-pre`` hook (#2688).

In a headless dispatch worker, a subagent spawn that sets a non-blank string
``name`` is refused. ``name`` makes the spawn an addressable in-process
teammate: it goes idle instead of returning, stays registered in the Stop
hook's ``background_tasks``, and so the Stop hook never completes the worker's
session. The plain spawn the retry asks for reports back through the ordinary
completion notification. The deferred Stop-hook reap rule for a teammate that
slips past this (a guard-off lane) is #2710.

``subagent_type`` is not looked at. The #2211 refusals of a fork and of an
omitted type were removed by #4596 (RFC 0028 G1); the stage docs still advise
against both shapes.

Fail-open throughout, like every other cw hook: a missing or malformed
context or any unexpected shape yields no verdict. The refusal ships behind
:attr:`~cw.models.OrchestratorConfig.subagent_spawn_guard_enabled` so an
operator can switch it off per-lane or globally without a code release. The
config is read only for a spawn that would otherwise be refused, so a config
that does not load never affects an ordinary spawn. A refusal is recorded only
in the worker's own transcript, through the stderr reason.
"""

from __future__ import annotations

import click

from cw.cli._hook_io import _context_str, active_headless_context, resolve_guard_enabled

# The tools this hook is wired to (cw.spawn_hooks._AGENT_TOOL_MATCHER). Re-checked
# here so a future matcher widening cannot silently extend the policy to a
# tool whose payload shape it was never written against.
_AGENT_TOOL_NAMES = frozenset({"Agent", "Task"})

# The top-level ``tool_input`` key that makes a spawn an addressable
# in-process teammate (#2688). Confirmed from the Agent tool's own input
# schema ("Name for the spawned agent. Makes it addressable via
# SendMessage") and from redacted transcripts, where it is a sibling of
# ``subagent_type``.
_NAME_KEY = "name"

# The last line of the denial reason: how to switch the policy off.
_KILL_SWITCH_GUIDANCE = (
    "False positive? Disable via subagent_spawn_guard_enabled: false "
    "(per-lane or global) in orchestrator.yaml -- see CONFIG_REFERENCE.md."
)

_NAMED_DENY_REASON = (
    "BLOCKED (#2688): cw agent-spawn-pre refused a subagent spawn that set "
    "`name`. A named spawn is an addressable in-process teammate: it goes "
    "idle instead of returning, stays registered in the Stop hook's "
    "background_tasks, and strands this worker's session (daemon never "
    "stopped, next stage blocked on worktree_occupied).\n"
    "Retry the same Agent call WITHOUT `name` (keep subagent_type; a plain "
    "subagent spawn reports back through the ordinary completion "
    "notification).\n"
    f"{_KILL_SWITCH_GUIDANCE}"
)


def _warn_unexpected_shape(detail: str) -> None:
    """Emit the loud fail-open warning.

    This command is wired only to the ``^(Agent|Task)$`` matcher, so a
    ``tool_input`` that is not a dict — or a ``name`` that is not a string — is
    anomalous, never routine. A wrong inference about the payload shape must
    degrade to "policy does not fire, and says so on every call it does not
    fire for" rather than "policy silently never fires".
    """
    click.echo(
        f"WARN (cw agent-spawn-pre, #2688): unexpected Agent PreToolUse "
        f"payload shape -- {detail}. Failing open (this spawn was NOT "
        "classified).",
        err=True,
    )


def _classify_name(raw: object) -> str | None:
    """Return the #2688 refusal reason for this ``name``, or None to allow.

    Only a non-blank string names a teammate. An absent key, JSON ``null``
    and a whitespace-only string all allow: none of them makes the spawn
    addressable, and over-refusing is an outage. A non-string value is an
    unexpected shape, so it warns and fails open like every other one here.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        _warn_unexpected_shape(f"tool_input.name is {type(raw).__name__}, expected str")
        return None
    if not raw.strip():
        return None
    return _NAMED_DENY_REASON


def classify_spawn(payload: dict[str, object] | None) -> str | None:
    """Return this spawn's refusal reason, or None to allow it.

    The kill switch is resolved last: resolving it reads the config, and an
    ordinary spawn must not depend on the config loading.
    """
    if payload is None or payload.get("tool_name") not in _AGENT_TOOL_NAMES:
        return None
    context = active_headless_context(payload)
    if context is None:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        _warn_unexpected_shape(
            f"tool_input is {type(tool_input).__name__}, expected dict"
        )
        return None
    reason = _classify_name(tool_input.get(_NAME_KEY))
    if reason is None or not resolve_guard_enabled(
        _context_str(context, "client"),
        _context_str(context, "lane"),
        "subagent_spawn_guard_enabled",
    ):
        return None
    return reason
