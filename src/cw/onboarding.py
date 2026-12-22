"""Agent-onboarding helpers wired into ``cw init``.

Each function is idempotent — safe to call multiple times. Skip-if-present
semantics avoid clobbering user customisations on re-runs.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import click
import yaml

from cw._git import run_git
from cw.atomic import atomic_write_bytes
from cw.claude_settings import SettingsReadFailure, read_settings

# Receives the exact bytes an install helper wrote. Not called when the helper
# changed nothing.
OnWrite = Callable[[bytes], None]

# Path to Claude Code user settings — enables test monkeypatching without
# module-local patching. Mirrors the pattern in doctor.py:93.
_CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"

# Base URLs for the two MCP proxy channels.
# Why: mirrors _DEFAULT_BASE_URL in cw_queue_events_channel.py — update
# together if port changes.
_QUEUE_EVENTS_BASE_URL = "http://127.0.0.1:8789"
# Why: mirrors _DEFAULT_BASE_URL in cw_pr_events_channel.py — update
# together if port changes.
_PR_EVENTS_BASE_URL = "http://127.0.0.1:8788"

# Marker inserted into CLAUDE.md to detect already-onboarded repos.
_CLAUDE_MD_MARKER = "<!-- cw-onboarding -->"


def user_settings_path() -> Path:
    """The Claude Code user settings file ``cw init`` adds its grant to."""
    return _CLAUDE_SETTINGS_PATH


def _write(path: Path, text: str, on_write: OnWrite | None) -> None:
    data = text.encode("utf-8")
    atomic_write_bytes(path, data)
    if on_write is not None:
        on_write(data)


def _load_for_merge(path: Path, field: str) -> dict[str, Any] | None:
    """Only initialize missing files. Preserve unreadable or malformed settings."""
    data = read_settings(path)
    if isinstance(data, SettingsReadFailure):
        if data.missing:
            return {}
    elif isinstance(data.get(field.split(".", maxsplit=1)[0], {}), dict):
        return data
    click.echo(f"cw init: cannot add to {field} in {path}, cw left it unchanged")
    return None


def _valid_hooks(items: object) -> bool:
    return isinstance(items, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("hooks", []), list)
        and all(isinstance(hook, dict) for hook in item.get("hooks", []))
        for item in items
    )


def register_mcp_servers(
    workspace_path: Path, client_name: str, *, on_write: OnWrite | None = None
) -> bool:
    """Merge cw-queue-events and cw-pr-events into ``<workspace>/.mcp.json``.

    Existing entries are preserved (skip-if-present semantics per key).
    Absent file is treated as ``{}``. Writes are atomic.
    Unparseable existing file → emit manual instruction, leave untouched.

    Returns True if anything was written, False if already configured.
    """
    mcp_path = workspace_path / ".mcp.json"

    existing = _load_for_merge(mcp_path, "mcpServers")
    if existing is None:
        return False
    servers = existing.setdefault("mcpServers", {})

    changed = False
    if "cw-queue-events" not in servers:
        servers["cw-queue-events"] = {
            "command": "cw",
            "args": ["queue-channel", "proxy", "--client-id", client_name],
            "env": {"CW_QUEUE_EVENTS_BASE_URL": _QUEUE_EVENTS_BASE_URL},
        }
        changed = True

    if "cw-pr-events" not in servers:
        servers["cw-pr-events"] = {
            "command": "cw",
            "args": ["pr-channel", "proxy", "--client-id", client_name],
            "env": {"CW_PR_EVENTS_BASE_URL": _PR_EVENTS_BASE_URL},
        }
        changed = True

    if changed:
        _write(mcp_path, json.dumps(existing, indent=2) + "\n", on_write)

    return changed


CW_ALLOWLIST_ENTRY = "Bash(cw:*)"


def install_cw_allowlist(*, on_write: OnWrite | None = None) -> bool:
    """Merge ``Bash(cw:*)`` into ``~/.claude/settings.json`` allow list.

    Skip-if-present. Unparseable JSON → emit manual instruction, return early
    (no raise, no write).

    Returns True if anything was written, False if already configured.
    """
    data = _load_for_merge(_CLAUDE_SETTINGS_PATH, "permissions.allow")
    if data is None:
        return False
    permissions = data.setdefault("permissions", {})
    allow = permissions.setdefault("allow", [])
    if not isinstance(allow, list):
        click.echo("cw init: invalid permissions.allow, user settings unchanged")
        return False

    if CW_ALLOWLIST_ENTRY in allow:
        return False

    allow.append(CW_ALLOWLIST_ENTRY)
    # The atomic rename would replace an owner's symlink, so write its target.
    target = _CLAUDE_SETTINGS_PATH.resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _write(target, json.dumps(data, indent=2) + "\n", on_write)
    except OSError:
        click.echo(
            "cw init: cannot add to permissions.allow in "
            f"{_CLAUDE_SETTINGS_PATH}, cw left it unchanged"
        )
        return False
    return True


_SESSIONSTART_COMMAND = "cw orchestrate status --json || true"


def install_sessionstart_hook(
    workspace_path: Path, *, on_write: OnWrite | None = None
) -> bool:
    """Add the ``cw orchestrate status`` SessionStart hook to the workspace settings.

    Target: ``<workspace>/.claude/settings.json`` (NOT ``.local.json``).
    Duplicate-detection traverses hooks.SessionStart entries; skip-if-present.
    Creates ``<workspace>/.claude/`` if absent.

    Returns True if anything was written, False if already configured.
    """
    claude_dir = workspace_path / ".claude"
    settings_path = claude_dir / "settings.json"

    claude_dir.mkdir(parents=True, exist_ok=True)

    data = _load_for_merge(settings_path, "hooks.SessionStart")
    if data is None:
        return False
    if not _valid_hooks(data.get("hooks", {}).get("SessionStart", [])):
        click.echo(f"cw init: invalid SessionStart hooks in {settings_path}, unchanged")
        return False

    # Duplicate detection: traverse hooks.SessionStart[*].hooks[*].command
    hooks: dict[str, Any] = data.setdefault("hooks", {})
    for item in hooks.get("SessionStart", []):
        for hook in item.get("hooks", []):
            if hook.get("command") == _SESSIONSTART_COMMAND:
                return False  # already present

    # Build or extend the hooks structure.
    session_start: list[Any] = hooks.setdefault("SessionStart", [])
    session_start.append(
        {
            "matcher": "",
            "hooks": [{"type": "command", "command": _SESSIONSTART_COMMAND}],
        }
    )

    _write(settings_path, json.dumps(data, indent=2) + "\n", on_write)
    return True


def install_claude_md_snippet(
    workspace_path: Path, *, on_write: OnWrite | None = None
) -> bool:
    """Append a cw-onboarding snippet to ``<workspace>/.claude/CLAUDE.md``.

    Always writes the snippet body (idempotent via the ``<!-- cw-onboarding -->``
    marker). Runs ``cw schema list`` as a probe; on non-zero exit, schema lines
    are omitted from the snippet but the snippet is still written.
    Creates ``<workspace>/.claude/`` if absent.

    Returns True if anything was written, False if already configured.
    """
    schema_ok = (
        subprocess.run(
            ["cw", "schema", "list"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )

    claude_dir = workspace_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_md = claude_dir / "CLAUDE.md"

    existing_text = ""
    if claude_md.exists():
        try:
            existing_text = claude_md.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            click.echo(f"cw init: cannot read {claude_md}, unchanged")
            return False

    if _CLAUDE_MD_MARKER in existing_text:
        return False  # already onboarded

    queue_port = _QUEUE_EVENTS_BASE_URL.rsplit(":", 1)[-1]
    pr_port = _PR_EVENTS_BASE_URL.rsplit(":", 1)[-1]
    schema_lines = (
        "- Run `cw schema <command>` for machine-readable output schemas;\n"
        "  most cw commands accept `--json`.\n"
        "- Example: `cw schema list` shows all available schemas.\n"
    )
    snippet = (
        "\n"
        f"{_CLAUDE_MD_MARKER}\n"
        "## cw Agent Integration\n"
        "\n"
        "This workspace is managed by `cw`. Background sessions receive tasks\n"
        "via the MCP channels wired in `.mcp.json`.\n"
        "\n"
        f"- Queue events: `cw-queue-events` MCP server (port {queue_port})\n"
        f"- PR events: `cw-pr-events` MCP server (port {pr_port})\n"
        "- Dispatch status: `cw orchestrate status` (SessionStart hook)\n"
        + (schema_lines if schema_ok else "")
    )

    try:
        _write(claude_md, existing_text + snippet, on_write)
    except OSError as exc:
        click.echo(f"cw init: could not write .claude/CLAUDE.md snippet: {exc}")
        return False
    return True


# --- Merge default (ADR-0026) ------------------------------------------------

MERGE_CONFIG_RELPATH = Path(".claude") / "project-config.yaml"
_MERGE_CONFIG_MODE = 0o644
_GIT_TIMEOUT_SECONDS = 30

VALUE_TRUE = "true"
VALUE_FALSE = "false"
VALUE_UNSET = "unset"
VALUE_UNREADABLE = "unreadable"

_COMMIT_FIRST_FIX = (
    "Commit .claude/project-config.yaml with an explicit value "
    "(pr.auto_merge: false means a human merges) to the default branch, push it, "
    "then run cw init again"
)


class MergeOutcome(StrEnum):
    """What setup did, or would do, about ``pr.auto_merge``."""

    WRITTEN = "written"
    EXISTING = "existing"
    COMMIT_FIRST = "commit_first"
    FAILED = "failed"


@dataclass(frozen=True)
class MergeDefault:
    """The merge setting's outcome for one repository.

    *path* is the file at the write root (``None`` when there is no write root).
    *value* is one of the ``VALUE_*`` constants. *cause* and *fix* are set for the
    two outcomes that refuse registration. *note* names a config file cw found but
    does not read.
    """

    outcome: MergeOutcome
    path: Path | None = None
    value: str = VALUE_UNSET
    cause: str = ""
    fix: str = ""
    note: str = ""


class _GitReadError(Exception):
    """git could not answer; the message is its first stderr line."""


def _git_read(path: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    """Stdout of ``git -C <path> <args>``, or "" for another exit code in *ok*."""
    try:
        done = run_git(
            ["-C", str(path), *args],
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        msg = f"git {args[0]} did not run: {type(exc).__name__}"
        raise _GitReadError(msg) from exc
    if done.returncode not in ok:
        lines = done.stderr.strip().splitlines()
        raise _GitReadError(lines[0] if lines else f"git exited {done.returncode}")
    return done.stdout.strip() if done.returncode == 0 else ""


def git_common_dir(path: Path) -> Path | None:
    """The common git dir of *path*, resolved; None when git cannot say.

    Two paths with the same common dir are the same repository.
    """
    try:
        return _common_dir(path)
    except _GitReadError:
        return None


def _common_dir(path: Path) -> Path:
    out = _git_read(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(out).resolve()


def _work_tree(path: Path) -> Path | None:
    """The toplevel of the work tree holding *path*, or None in a bare repository."""
    if _git_read(path, "rev-parse", "--is-inside-work-tree") != "true":
        return None
    return Path(_git_read(path, "rev-parse", "--show-toplevel")).resolve()


def _write_root(path: Path) -> Path | None:
    common = _common_dir(path)
    if common.name != ".git":
        return None
    if _git_read(path, "config", "--type=bool", "--get", "core.bare", ok=(0, 1)) == (
        "true"
    ):
        return None
    git_dir = _git_read(path, "rev-parse", "--path-format=absolute", "--git-dir")
    linked = Path(git_dir).resolve() != common
    if not linked and _work_tree(path) != common.parent:
        return None
    return common.parent


def main_checkout_root(path: Path) -> Path | None:
    """The checkout whose ``project-config.yaml`` the merge gate reads, or None.

    The parent of the common git dir, as ``merge_policy.main_checkout_config``
    resolves it, so a subdirectory or a linked worktree maps to the main
    checkout. None for a submodule, a separate git dir, a bare repository, a work
    tree that is not beside its git dir, and when git cannot answer.
    """
    try:
        return _write_root(path)
    except _GitReadError:
        return None


def _bool_value(auto_merge: bool) -> str:
    return VALUE_TRUE if auto_merge else VALUE_FALSE


def merge_value(text: str) -> str:
    """The ``pr.auto_merge`` value *text* declares (see :class:`MergeDefault`)."""
    try:
        raw = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return VALUE_UNREADABLE
    if raw is None:
        return VALUE_UNSET
    if not isinstance(raw, dict):
        return VALUE_UNREADABLE
    block = raw.get("pr")
    if block is None or (isinstance(block, dict) and "auto_merge" not in block):
        return VALUE_UNSET
    value = block["auto_merge"] if isinstance(block, dict) else None
    return _bool_value(value) if isinstance(value, bool) else VALUE_UNREADABLE


def _committed_refs(path: Path, default_branch: str) -> list[str]:
    """The refs whose committed config makes this an existing setup.

    ``origin``'s default branch and ``origin/<branch>``; the local branch instead
    when there is no ``origin`` or it has no tracking ref (a bare clone).
    """
    tracking = _git_read(
        path, "for-each-ref", "--format=%(refname)", "refs/remotes/origin"
    )
    if "origin" not in _git_read(path, "remote").split() or not tracking:
        return [f"refs/heads/{default_branch}"]
    head = _git_read(
        path, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", ok=(0, 1)
    )
    # An unset head or a missing ref resolves to no commit in _committed_value.
    return [head, f"refs/remotes/origin/{default_branch}"]


def _committed_value(path: Path, default_branch: str) -> str | None:
    """The committed config's value on the first ref that carries one, else None."""
    relpath = MERGE_CONFIG_RELPATH.as_posix()
    for ref in _committed_refs(path, default_branch):
        commit = _git_read(
            path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", ok=(0, 1)
        )
        if commit and _git_read(path, "ls-tree", "--full-tree", commit, "--", relpath):
            return merge_value(_git_read(path, "show", f"{commit}:{relpath}"))
    return None


def _has_marker(root: Path) -> bool:
    """Whether *root*'s CLAUDE.md carries the cw-onboarding marker; may raise."""
    try:
        text = (root / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return False
    return _CLAUDE_MD_MARKER in text


def _marker_state(roots: set[Path]) -> tuple[bool, str]:
    """``(any root is marked, first unreadable marker file's cause)``."""
    problem = ""
    for root in sorted(roots):
        try:
            if _has_marker(root):
                return True, ""
        except (OSError, UnicodeError) as exc:
            path = root / ".claude" / "CLAUDE.md"
            problem = problem or f"{path} cannot be read ({type(exc).__name__})"
    return False, problem


def _failed(cause: str, fix: str, path: Path | None = None) -> MergeDefault:
    return MergeDefault(MergeOutcome.FAILED, path=path, cause=cause, fix=fix)


def _file_value(path: Path) -> str:
    try:
        return merge_value(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return VALUE_UNREADABLE


def _stray_note(root: Path | None, toplevel: Path | None) -> str:
    """Name a config file at *toplevel* that the merge gate does not read."""
    if toplevel is None or toplevel == root:
        return ""
    stray = toplevel / MERGE_CONFIG_RELPATH
    if not stray.exists():
        return ""
    return (
        f"{stray} is not committed and is not in the main checkout, so it is not "
        "read for the merge check or for other worktrees"
    )


def inspect_merge_setting(
    workspace: Path, *, default_branch: str, shared: bool
) -> MergeDefault:
    """What setup would do about ``pr.auto_merge`` for *workspace*; writes nothing.

    *shared* says another registered client already uses this repository. The
    ``written`` outcome means "would be written". Never raises.
    """
    try:
        return _inspect(workspace, default_branch, shared=shared)
    except _GitReadError as exc:
        return _failed(
            f"git could not read {workspace}: {exc}", "Repair the repository"
        )


def _inspect(workspace: Path, default_branch: str, *, shared: bool) -> MergeDefault:
    root = _write_root(workspace)
    toplevel = _work_tree(workspace)
    path = root / MERGE_CONFIG_RELPATH if root is not None else None
    on_disk = path is not None and path.exists()
    committed = _committed_value(workspace, default_branch)
    marked, problem = _marker_state({r for r in (root, toplevel) if r is not None})
    if shared or marked or on_disk or committed is not None:
        value = _file_value(path) if path is not None and on_disk else committed
        return MergeDefault(
            MergeOutcome.EXISTING, path=path, value=value or VALUE_UNSET
        )
    if path is not None and path.is_symlink():
        problem = f"{path} is a dangling symlink"
    if problem:
        return _failed(problem, "Repair or remove it, then run cw init again", path)
    note = _stray_note(root, toplevel)
    if path is None:
        return MergeDefault(
            MergeOutcome.COMMIT_FIRST,
            cause=(
                f"{workspace} has no main checkout to keep the merge setting in "
                "(a bare repository, a submodule or a separate git dir)"
            ),
            fix=_COMMIT_FIRST_FIX,
            note=note,
        )
    return MergeDefault(MergeOutcome.WRITTEN, path=path, note=note)


def merge_default_bytes(*, auto_merge: bool) -> bytes:
    """The whole ``project-config.yaml`` setup writes for a new repository."""
    return f"pr:\n  auto_merge: {_bool_value(auto_merge)}\n".encode()


def write_merge_default(path: Path, *, auto_merge: bool) -> MergeDefault:
    """Create the config file at *path* (from :func:`inspect_merge_setting`).

    An existing file, whatever it holds, is left alone. Raises ``OSError`` when
    the write fails.
    """
    if path.exists():
        return MergeDefault(MergeOutcome.EXISTING, path=path, value=_file_value(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_merge_default(path, auto_merge=auto_merge)
    return MergeDefault(MergeOutcome.WRITTEN, path=path, value=_bool_value(auto_merge))


def replace_merge_default(path: Path, *, auto_merge: bool) -> bytes:
    """Write *auto_merge* over a file this run created; return the bytes written."""
    data = merge_default_bytes(auto_merge=auto_merge)
    atomic_write_bytes(path, data, mode=_MERGE_CONFIG_MODE)
    return data
