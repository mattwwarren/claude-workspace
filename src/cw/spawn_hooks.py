"""Stop-hook and PreToolUse template written into a worker's settings.local.json.

Moved out of :mod:`cw.spawn` (#3967 Commit A, a pure move): ``spawn.py`` is
over the module-size ceiling, and the removal helpers that land in later
commits must match exactly what :func:`_build_hook_settings` writes, so the
template lives beside them.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

from cw.cli._lazy import (
    GUARD_GIT_STASH_COMMAND,
    GUARD_HOOK_INSTALL_COMMAND,
    GUARD_HOST_KILL_COMMAND,
)
from cw.models import BASH_TOOL_NAME, MONITOR_TOOL_NAME

if TYPE_CHECKING:
    from pathlib import Path


# Hook matcher for the subagent-spawning tool (#1646).
#
# The name was settled EMPIRICALLY, not from the ticket's prose. A temporary
# catch-all hook installed in a live dispatch worktree (2026-08-12) captured a
# real subagent spawn's PreToolUse and PostToolUse payloads: both report
# `"tool_name": "Agent"`. The ticket text (and Claude Code's older docs) call
# it the `Task` tool, so `Task` is kept as an alternation branch for version
# robustness -- a wrong single guess here means the mechanism silently never
# fires, with no fixture able to catch it.
#
# Anchored deliberately. Claude Code treats the matcher as a regex, and an
# unanchored `Task` would also match unrelated tool names (`TaskStop`), pairing
# a spurious increment with a spurious decrement. The anchored form was
# verified against the same live harness: it fires for a subagent spawn and
# does not fire for `Bash`.
#
# 2026-08-19 re-verification (#1947): the PostToolUse:Agent decrement this
# matcher used to drive was confirmed HOLLOW by replaying a live async
# `Agent(isolation="worktree")` spawn (session ea2f3d42, ticket #1902) --
# `PostToolUse:Agent` fired at 13:12:09.513Z, ~3.9s after the matching
# PreToolUse and paired with the `Async agent launched successfully.`
# tool_result at 13:12:09.763Z (launch-return), while the harness's own
# turn_duration record at 13:12:13.028Z still reported
# `pendingBackgroundAgentCount: 1`. The stamp balanced to 0 while the
# subagent was, per the harness's own accounting, still running. The
# PostToolUse wiring for this matcher is removed; `cw signal-stop`
# (`cli/stop_hook/`) now snapshots/clears `agent_spawn_stamp.unresolved_count`
# off the Stop hook payload's own `background_tasks` list instead -- a signal
# that tracks the harness's live turn-accounting rather than a tool-call
# return that races ahead of it. This matcher constant is now read only by
# the PreToolUse entry below.
_AGENT_TOOL_MATCHER = "^(Agent|Task)$"

# One command backs both the Bash and the Monitor PreToolUse entries (#2303),
# so the two refusals share a single classifier and cannot drift apart. The
# matchers themselves are cw.models.BASH_TOOL_NAME / MONITOR_TOOL_NAME, the same
# constants that classifier branches on.
_BACKGROUND_TOOL_GUARD_COMMAND = "cw background-tool-guard-pre"


def _stop_hook_command(context_path: Path) -> str:
    """Return the Stop hook command for a worktree whose context file is *context_path*.

    #2226. ``cw signal-stop`` is a no-op in any session cw did not spawn -- it
    reads the hook payload's ``cwd``, finds no ``.claude/cw-context.json`` and
    returns -- but it pays a full Python interpreter start plus ``from cw.cli
    import main`` to reach that conclusion: measured at ~250ms per invocation
    against ~1.5ms for the shell guard below. On a user-level install (the
    shape #2226 was filed for) that is ~250ms on every turn of every Claude
    session on the machine.

    The guard is one POSIX-sh existence test on the **absolute** path of the
    context file this same code writes, in front of the unchanged call:
    ``[ -f '<abs>/.claude/cw-context.json' ] || exit 0; cw signal-stop``.
    cw writes the hook and the file together, per worktree, so the path is
    known at injection time and is stable for the life of the worktree. That
    makes the guard identity-free and unable to skip a dispatch worker: it
    depends on no environment variable (ADR-0003 rejected env vars as the
    identity channel -- ``claude --bg`` does not propagate the caller's
    environment, #133) and on no ambient cwd (a worker's cwd legitimately
    moves during a turn, e.g. into a detached gate worktree). An earlier
    revision keyed the test on ``$CLAUDE_PROJECT_DIR`` with a hook-cwd
    fallback; both are ambient, and when neither pointed at the session
    worktree it skipped ``cw signal-stop`` and lost the completion signal.

    The path is ``shlex.quote``-d so a worktree path with spaces or shell
    metacharacters stays one word; ``json.dumps`` escapes the result when the
    settings file is rendered. A hand-written or user-level copy of the hook
    has no such path to bake in -- ``cw doctor``'s ``stop-hook-scope`` check
    is what surfaces that shape.
    """
    return f"[ -f {shlex.quote(str(context_path))} ] || exit 0; cw signal-stop"


def _build_hook_settings(context_path: Path) -> dict[str, dict[str, list[object]]]:
    """Return the ``settings.local.json`` content for a worktree.

    *context_path* is the absolute path of the worktree's ``cw-context.json``;
    it is baked into the Stop hook's guard (see :func:`_stop_hook_command`).
    Everything else is a per-worktree constant.
    """
    return {
        "hooks": {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _stop_hook_command(context_path),
                        }
                    ],
                }
            ],
            # PreToolUse guard (#940 R5): blocks a Bash tool call when the
            # worker's cwd resolves to the operator main checkout
            # (workspace_path in cw-context.json), preventing the #925/#766
            # isolation breach. Fail-open (exit 0) on any missing/malformed
            # context so it never blocks legit work.
            # The second command on the Bash matcher is `cw guard-busy-wait`
            # (#1946): it blocks a bare `true`/`:`/`sleep` no-op, a `while`/
            # `until` loop on `pgrep`/`pidof` (#3029), and an identical command
            # repeated past the configured threshold inside a rolling window.
            # Appended to THIS entry's hooks list rather than a
            # second "Bash"-matched entry (one matcher, many commands, as Stop).
            # Fail-open; busy_wait_guard_enabled in orchestrator.yaml.
            # The third is `cw background-tool-guard-pre` (#2303): in a
            # headless worker it refuses `run_in_background: true`, which has
            # no completion-notification path for a headless DAEMON session
            # (#2250/#2280/#2275). The same command also backs the "Monitor"
            # entry below — one classifier branching on tool_name, so the two
            # refusals cannot drift. Disable-able per lane or globally via
            # background_tool_guard_enabled in orchestrator.yaml. The
            # harness's PreToolUse chain runs for a subagent's own tool calls
            # in the same worktree cwd (#2275 transcript evidence), so this
            # covers the impl-subagent path the wedges actually took.
            "PreToolUse": [
                {
                    "matcher": BASH_TOOL_NAME,
                    "hooks": [
                        {"type": "command", "command": "cw guard-cwd"},
                        {"type": "command", "command": "cw guard-busy-wait"},
                        {
                            "type": "command",
                            "command": _BACKGROUND_TOOL_GUARD_COMMAND,
                        },
                        # #3076: refuses `pre-commit install`/`uninstall`, which
                        # rewrite the .git/hooks every worktree shares.
                        {"type": "command", "command": GUARD_HOOK_INSTALL_COMMAND},
                        # #1418: refuses bare `git stash`/`stash pop`, which act
                        # on the stash stack every worktree shares.
                        {"type": "command", "command": GUARD_GIT_STASH_COMMAND},
                        # #4062: refuses pkill/killall, which match processes
                        # across the whole host, not this worktree.
                        {"type": "command", "command": GUARD_HOST_KILL_COMMAND},
                    ],
                },
                # #1646: stamp an unresolved-subagent-spawn marker before the
                # spawn starts. The matching PostToolUse decrement was removed
                # by #1947 -- see the re-verification note above
                # _AGENT_TOOL_MATCHER.
                # The stamp half still never blocks. #2211 folded a spawn-shape
                # policy into the same command (no new hook, no new interpreter
                # start, and already-provisioned worktrees pick it up on a cw
                # upgrade since they reference the command by name): in a
                # headless worker it refuses both an explicitly-forked subagent
                # and one naming no subagent_type at all, since neither enters
                # cw's roster (#2017) and a fork also inherits the parent's
                # implementation mandate. Default-on, disable-able per lane or
                # globally via subagent_spawn_guard_enabled in
                # orchestrator.yaml. Every other spawn shape still allows.
                {
                    "matcher": _AGENT_TOOL_MATCHER,
                    "hooks": [{"type": "command", "command": "cw agent-spawn-pre"}],
                },
                # #2303: refuse the Monitor tool in a headless worker — it
                # watches a background task for an interactive operator, and
                # a headless turn that ends waiting on it never resumes. See
                # the Bash entry above for the shared command and toggle.
                {
                    "matcher": MONITOR_TOOL_NAME,
                    "hooks": [
                        {"type": "command", "command": _BACKGROUND_TOOL_GUARD_COMMAND}
                    ],
                },
            ],
        }
    }
