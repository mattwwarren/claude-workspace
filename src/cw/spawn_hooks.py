"""Stop-hook and PreToolUse template written into a worker's settings.local.json.

Moved out of :mod:`cw.spawn` (#3967 Commit A, a pure move): ``spawn.py`` is
over the module-size ceiling, and the removal helpers below must match exactly
what :func:`_build_hook_settings` writes, so the template lives beside them.

The removal half (#3967) is the inverse of ``spawn._write_hook_context`` for a
checkout that is not a dispatch worktree: it strips only cw's own entries from
``settings.local.json`` and removes ``cw-context.json`` and its lock, and only
while the context file still names the session whose files are being removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shlex
from typing import TYPE_CHECKING, NamedTuple

from cw._hook_context import _read_cw_context
from cw.atomic import atomic_write_bytes, atomic_write_text
from cw.cli._lazy import (
    GUARD_GIT_STASH_COMMAND,
    GUARD_HOOK_INSTALL_COMMAND,
    GUARD_HOST_KILL_COMMAND,
)
from cw.exceptions import HookContextConflictError
from cw.models import (
    BASH_TOOL_NAME,
    HOOK_CONTEXT_RELATIVE_PATH,
    MONITOR_TOOL_NAME,
    TERMINAL_SESSION_STATUSES,
)
from cw.session_retention import find_session_by_id
from cw.worktree._paths import resolve_worker_tmpdir

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from cw.models import Session

logger = logging.getLogger(__name__)

_SETTINGS_FILE_NAME = "settings.local.json"
_LOCK_FILE_NAME = "cw-context.json.lock"
_TMPDIR_ENV_KEYS = ("TMPDIR", "TMP", "TEMP")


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


# ---------------------------------------------------------------------------
# Removal (#3967)
# ---------------------------------------------------------------------------


def _context_owner(worktree: Path) -> str | None:
    """The ``session_id`` in *worktree*'s ``cw-context.json``, or None."""
    context = _read_cw_context(str(worktree))
    if context is None:
        return None
    owner = context.get("session_id")
    return owner if isinstance(owner, str) and owner else None


def _cw_hook_commands(context_path: Path) -> set[str]:
    """Every hook command the template writes for *context_path*, derived not copied."""
    commands: set[str] = set()
    for entries in _build_hook_settings(context_path.resolve())["hooks"].values():
        for entry in entries:
            hooks = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(hooks, list):
                continue
            commands.update(
                hook["command"]
                for hook in hooks
                if isinstance(hook, dict) and isinstance(hook.get("command"), str)
            )
    return commands


def _strip_matcher_entry(entry: object, commands: set[str]) -> tuple[object, bool]:
    """Return *entry* without cw's commands, and whether it should be dropped.

    An entry is dropped only when cw's removal emptied it: an operator's own
    empty entry, or a shape the template never writes, passes through.
    """
    if not isinstance(entry, dict):
        return entry, False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return entry, False
    kept = [
        hook
        for hook in hooks
        if not (isinstance(hook, dict) and hook.get("command") in commands)
    ]
    if len(kept) == len(hooks):
        return entry, False
    return {**entry, "hooks": kept}, not kept


def _strip_hooks(hooks: object, commands: set[str]) -> object:
    """Return the settings ``hooks`` value without cw's entries.

    An event is dropped only when this removal emptied it.
    """
    if not isinstance(hooks, dict):
        return hooks
    result: dict[str, object] = {}
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            result[event] = entries
            continue
        kept: list[object] = []
        changed = False
        for entry in entries:
            stripped, drop = _strip_matcher_entry(entry, commands)
            changed = changed or drop or stripped is not entry
            if not drop:
                kept.append(stripped)
        if kept or not changed:
            result[event] = kept
    return result


def _strip_env(env: object, tmpdir: str) -> object:
    """Return the settings ``env`` value without cw's TMPDIR pins.

    A key is removed only when its value is exactly the per-worktree scratch
    dir cw wrote, so an operator's own value survives.
    """
    if not isinstance(env, dict):
        return env
    return {
        key: value
        for key, value in env.items()
        if not (key in _TMPDIR_ENV_KEYS and value == tmpdir)
    }


def _cleaned_settings(
    worktree: Path, context_path: Path, settings_path: Path
) -> dict[str, object] | None:
    """Return the parsed settings without cw's entries, or None to leave the file.

    None for a missing, unreadable, malformed or non-object file: an operator's
    file that cw cannot parse is never rewritten.
    """
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("left %s in place: cannot parse it: %s", settings_path, exc)
        return None
    if not isinstance(raw, dict):
        logger.warning("left %s in place: it is not a JSON object", settings_path)
        return None
    cleaned: dict[str, object] = dict(raw)
    commands = _cw_hook_commands(context_path)
    tmpdir = str(resolve_worker_tmpdir(worktree.resolve()))
    if "hooks" in cleaned:
        _replace_or_drop(cleaned, "hooks", _strip_hooks(cleaned["hooks"], commands))
    if "env" in cleaned:
        _replace_or_drop(cleaned, "env", _strip_env(cleaned["env"], tmpdir))
    return cleaned


def _prior_worker_profile(
    path: Path, remaining: dict[str, object], generated: Mapping[str, object]
) -> bool:
    """Allow profile opt-out only for a complete worker-generated template."""
    if set(remaining) != {
        "disableBundledSkills",
        "syncClaudeAiSkills",
        "syncClaudeAiPlugins",
        "skillOverrides",
        "enabledPlugins",
    }:
        return False
    plugins = remaining["enabledPlugins"]
    if not isinstance(plugins, dict) or any(v is not False for v in plugins.values()):
        return False
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    return raw == {
        "hooks": generated["hooks"],
        "env": generated["env"],
        "disableBundledSkills": True,
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        "skillOverrides": remaining["skillOverrides"],
        "enabledPlugins": remaining["enabledPlugins"],
    }


def check_worker_settings(
    worktree: Path,
    context_path: Path,
    settings_path: Path,
    generated: Mapping[str, object],
) -> None:
    """Refuse to replace a file containing anything outside the worker template."""
    if not settings_path.exists() and not settings_path.is_symlink():
        return
    remaining = (
        None
        if settings_path.is_symlink()
        else _cleaned_settings(worktree, context_path, settings_path)
    )
    if remaining is not None:
        # A copied worktree can still pin all three scratch variables to
        # its old .cw/tmp. Refresh only this exact worker-shaped block.
        env = remaining.get("env")
        if isinstance(env, dict):
            pin = env.get("TMPDIR")
            if (
                isinstance(pin, str)
                and pin.endswith("/.cw/tmp")
                and env == dict.fromkeys(_TMPDIR_ENV_KEYS, pin)
            ):
                remaining.pop("env")
        if _prior_worker_profile(settings_path, remaining, generated):
            return
        # A linked worker's previous profile can contain only plugin
        # disables. Retaining these in the active file breaks ticket routing.
        # Keep a private recovery copy before installing the current profile.
        prior = remaining.get("enabledPlugins")
        if (
            set(remaining) == {"enabledPlugins"}
            and isinstance(prior, dict)
            and all(value is False for value in prior.values())
            and "enabledPlugins" in generated
            and (worktree / ".git").is_file()
        ):
            payload = settings_path.read_bytes()
            digest = hashlib.sha256(payload).hexdigest()
            backup = worktree / ".cw" / f"settings.local.{digest}.backup"
            backup.parent.mkdir(exist_ok=True)
            atomic_write_bytes(backup, payload)
            return
        if all(k in generated and generated[k] == v for k, v in remaining.items()):
            return
    msg = f"Cannot replace {settings_path}. Review and move it aside first."
    raise HookContextConflictError(msg)


def _replace_or_drop(cleaned: dict[str, object], key: str, stripped: object) -> None:
    """Set ``cleaned[key]``, or drop it when stripping emptied a non-empty value."""
    if stripped == {} and cleaned[key] != {}:
        del cleaned[key]
    else:
        cleaned[key] = stripped


def _write_or_unlink_settings(settings_path: Path, cleaned: dict[str, object]) -> None:
    """Unlink an emptied settings file, else rewrite it; log, never raise."""
    try:
        if cleaned:
            atomic_write_text(settings_path, json.dumps(cleaned, indent=2) + "\n")
        else:
            settings_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not update %s: %s", settings_path, exc)


def _unlink(path: Path) -> None:
    """Unlink *path*; a failure is logged, never raised."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not remove %s: %s", path, exc)


def remove_cw_hook_files(worktree: Path, *, session_id: str) -> None:
    """Remove cw's hook and context files from *worktree* for *session_id*.

    Acts only while ``cw-context.json`` names *session_id*. Strips cw's own
    entries from ``settings.local.json`` (every key, hook and env var that is
    not cw's survives), then removes ``cw-context.json`` and its lock. Never
    raises: an unreadable or unwritable file is logged and left.

    Why the owner is re-read before each write: ``_write_hook_context`` may
    overwrite the files for a new session once the old one is terminal, and a
    removal that ran on the first read would delete the new session's files.
    The re-checks narrow that race; they do not close it, because
    ``_write_hook_context`` takes no lock and writes the settings before the
    context, so a spawn between those two writes still reads as the old owner.
    """
    if _context_owner(worktree) != session_id:
        return
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    settings_path = context_path.with_name(_SETTINGS_FILE_NAME)
    cleaned = _cleaned_settings(worktree, context_path, settings_path)
    if cleaned is not None:
        if _context_owner(worktree) != session_id:
            return
        _write_or_unlink_settings(settings_path, cleaned)
    if _context_owner(worktree) != session_id:
        return
    _unlink(context_path)
    _unlink(context_path.with_name(_LOCK_FILE_NAME))
    logger.info("removed cw hook files for session %s from %s", session_id, worktree)


def remove_main_checkout_hook_files(session: Session) -> None:
    """Remove *session*'s cw files when it is homed on the client's main checkout.

    A dispatch worker lives in its own worktree and never matches, so its files
    are untouched. Called when a session is closed or completes through the
    Stop hook.
    """
    home = session.worktree_path or session.workspace_path
    if home.resolve() == session.workspace_path.resolve():
        remove_cw_hook_files(home, session_id=session.id)


class KeptHookFiles(NamedTuple):
    """cw files :func:`clear_stale_main_checkout_hooks` left in place.

    *live* is True when the owner resolved to a non-terminal session, False when
    the owner could not be found.
    """

    session_id: str
    live: bool


def _resolve_owner(owner: str) -> Session | None:
    """The session that is exactly *owner*, hot state then archives, or None.

    An unreadable archive counts as not found: this caller deletes files, so an
    owner it cannot prove terminal is kept.
    """
    try:
        found = find_session_by_id(owner)
    except (OSError, ValueError) as exc:
        logger.warning("cannot resolve the owner %s of cw hook files: %s", owner, exc)
        return None
    return found if found is not None and found.id == owner else None


def clear_stale_main_checkout_hooks(workspace: Path) -> KeptHookFiles | None:
    """Remove cw files in *workspace* left by a terminal session; report any kept.

    Deletes only for an owner that resolves to a terminal session. Absence from
    state is not proof of staleness, because a spawn writes its files before the
    session is registered. Returns None when nothing was kept.
    """
    owner = _context_owner(workspace)
    if owner is None:
        return None
    found = _resolve_owner(owner)
    if found is None:
        return KeptHookFiles(owner, live=False)
    if found.status not in TERMINAL_SESSION_STATUSES:
        return KeptHookFiles(owner, live=True)
    remove_cw_hook_files(workspace, session_id=owner)
    return None
