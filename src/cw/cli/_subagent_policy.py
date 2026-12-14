"""Spawn-shape policy for the ``cw agent-spawn-pre`` hook (#2211).

#2017 established the rule this enforces: cw must own the launch of any agent
it is responsible for monitoring. A harness subagent never enters the session
roster, so cw cannot see it start, cannot observe what it does, and has no
channel to stop it. #2211 is the uncovered case — an impl worker forked a
subagent for a read-only lookup, the fork inherited the surrounding
implementation mandate, and it edited, committed and pushed to the live
feature branch before the parent's stop message won the race.

A fork is the worst shape available: it inherits the parent's full tool set
*and* its context, so neither capability nor prompt constrains it. A spawn
that names no type at all is the same problem one step removed — it takes no
roster entry either, and nothing on the record says what it was allowed to
do. This module refuses both, in headless dispatch workers only:

- an explicit ``fork`` (any case) or blank ``subagent_type`` → **deny**;
- ``subagent_type`` absent from the payload entirely → **deny**;
- a non-blank string ``name`` (#2688), checked only after the type passes
  → **deny**;
- anything else, or any shape it cannot classify → no verdict.

#2688 is a different hazard from the two above. ``name`` makes the spawn an
addressable in-process teammate: it goes idle instead of returning, stays
registered in the Stop hook's ``background_tasks``, and so the Stop hook
never completes the worker's session. The plain spawn the retry asks for
reports back through the ordinary completion notification. The type is
classified first, so a named fork or a named untyped spawn is refused for
its #2211 reason; a type shape-warning still falls through to the name
check. The deferred Stop-hook reap rule for a teammate that slips past this
(a guard-off lane) is #2710.

Denying the omitted case was gated on a complete spawn-site inventory, for a
concrete reason: refusing a caller that has nothing correct to retry with is
not a guard, it is an outage. ``review-sweep.md`` was the last gap, and it
closed by resolution rather than by registration — its six role names
(``Bug Hunter``, ``CLAUDE.md Auditor``, ...) were never agent types at all,
just prompt-defined roles already running as implicitly-general-purpose
agents, so stating ``general-purpose`` explicitly changed no behavior.
#2253 settled that they stay prompt-defined roles; no agent definitions were
minted for them. With every ``.claude/commands/*.md`` spawn site typed, the
refusal is actionable and ships.

The deferred half of #2211 — refusing a *git mutation* from a non-writer
subagent, and the durable ``guard.subagent_action`` event that would record
one — is #2248. Nothing here records an event: a refusal, the #2688 one
included, is visible only in the worker's own transcript via the stderr
reason, and nothing is allowed-but-noteworthy any more now that the omitted
case denies.

Fail-open throughout, like every other cw hook: a missing or malformed
context, an unreadable config, or any unexpected shape yields no verdict.
The three denials above are the only deliberate exceptions, and all ship
behind :attr:`~cw.models.OrchestratorConfig.subagent_spawn_guard_enabled` so
an operator can switch them off per-lane or globally without a code release.
That switch is coarse: turning it off disables all three, not one.
"""

from __future__ import annotations

import click

from cw.cli._hook_io import _context_str, active_headless_context, resolve_guard_enabled

# The refused values, compared case-insensitively after stripping. A blank
# string is grouped with "fork" rather than with an omitted key: a caller that
# sent the field and left it empty named a type and named nothing, which is
# the fork shape with extra steps. Both groups deny; the split survives only
# because the two reasons say different things about what went wrong.
_FORK_SUBAGENT_TYPES = frozenset({"", "fork"})

# The tools this hook is wired to (cw.spawn_hooks._AGENT_TOOL_MATCHER). Re-checked
# here so a future matcher widening cannot silently extend the policy to a
# tool whose payload shape it was never written against.
_AGENT_TOOL_NAMES = frozenset({"Agent", "Task"})

_SUBAGENT_TYPE_KEY = "subagent_type"

# The top-level ``tool_input`` key that makes a spawn an addressable
# in-process teammate (#2688). Confirmed from the Agent tool's own input
# schema ("Name for the spawned agent. Makes it addressable via
# SendMessage") and from redacted transcripts, where it is a sibling of
# ``subagent_type``.
_NAME_KEY = "name"

# Shared by every denial reason below: how to switch the policy off. Kept as
# one constant so the messages cannot drift apart the way the rest of this
# paragraph already did once (#2211 round 3).
_KILL_SWITCH_GUIDANCE = (
    "False positive? Disable via subagent_spawn_guard_enabled: false "
    "(per-lane or global) in orchestrator.yaml -- see CONFIG_REFERENCE.md."
)

# Shared by both #2211 denial reasons below: what to retry with.
_RETRY_GUIDANCE = (
    "Retry with an explicitly named subagent_type: "
    '"general-purpose" for real work, or "Read Only Helper" '
    "(tools: Read/Grep/Glob, no Bash) for an extraction or lookup that must "
    "not be able to write.\n"
    f"{_KILL_SWITCH_GUIDANCE}"
)

_DENY_REASON = (
    "BLOCKED (#2211): cw agent-spawn-pre refused a subagent spawn with "
    "subagent_type={value!r}. A forked subagent inherits this worker's tools "
    "AND its implementation mandate, and never enters cw's session roster -- "
    "cw cannot see it start, observe what it does, or stop it (#2017).\n"
    f"{_RETRY_GUIDANCE}"
)

_OMITTED_DENY_REASON = (
    "BLOCKED (#2211): cw agent-spawn-pre refused a subagent spawn that named "
    "no subagent_type at all. An unnamed spawn never enters cw's session "
    "roster -- cw cannot see it start, observe what it does, or stop it "
    "(#2017) -- and leaves no record of what it was permitted to do.\n"
    f"{_RETRY_GUIDANCE}"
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
    """Emit the loud fail-open warning, mirroring ``cw guard-busy-wait``'s.

    This command is wired only to the ``^(Agent|Task)$`` matcher, so a
    ``tool_input`` that is not a dict — or a ``subagent_type`` or ``name``
    that is not a string — is anomalous, never routine. A wrong inference
    about the payload shape must degrade to "policy does not fire, and says
    so on every call it does not fire for" rather than "policy silently
    never fires".
    """
    click.echo(
        f"WARN (cw agent-spawn-pre, #2211): unexpected Agent PreToolUse "
        f"payload shape -- {detail}. Failing open (this spawn was NOT "
        "classified).",
        err=True,
    )


def _classify_subagent_type(raw: object) -> str | None:
    """Return the refusal reason for this ``subagent_type``, or None to allow.

    A key that was never sent and one sent as JSON ``null`` are the same
    thing here — no type was named — so both arrive as None and refuse
    together. A blank string is *not* one of them: it goes to the fork branch
    below, because a caller that sent the field and left it empty said
    something, and what it said is the fork shape with extra steps.
    """
    if raw is None:
        return _OMITTED_DENY_REASON
    if not isinstance(raw, str):
        _warn_unexpected_shape(
            f"tool_input.subagent_type is {type(raw).__name__}, expected str"
        )
        return None
    if raw.strip().lower() in _FORK_SUBAGENT_TYPES:
        return _DENY_REASON.format(value=raw)
    return None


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
    """Return this spawn's refusal reason, or None to allow it silently.

    A reason is always a refusal: since the spawn-site inventory closed there
    is no allowed-but-noteworthy shape left to report, so the return type is
    the message itself rather than a verdict record with a constant flag.
    """
    if payload is None:
        return None
    context = active_headless_context(payload)
    if context is None:
        return None
    if not resolve_guard_enabled(
        _context_str(context, "client"),
        _context_str(context, "lane"),
        "subagent_spawn_guard_enabled",
    ):
        return None
    if payload.get("tool_name") not in _AGENT_TOOL_NAMES:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        _warn_unexpected_shape(
            f"tool_input is {type(tool_input).__name__}, expected dict"
        )
        return None
    return _classify_tool_input(tool_input)


def _classify_tool_input(tool_input: dict[str, object]) -> str | None:
    """Chain the per-key classifiers over an Agent ``tool_input``.

    Type first, so a named fork or a named untyped spawn is refused for its
    #2211 reason. A type shape-warning returns None and still falls through
    to the #2688 name check: the chain never short-circuits on a warning.
    """
    type_reason = _classify_subagent_type(tool_input.get(_SUBAGENT_TYPE_KEY))
    if type_reason is not None:
        return type_reason
    return _classify_name(tool_input.get(_NAME_KEY))
