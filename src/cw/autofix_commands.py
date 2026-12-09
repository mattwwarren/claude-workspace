"""The trusted autofix commands an autofix-only proof may run (#3729).

:func:`trusted_autofix_commands` reads the repo's lint and format autofix
commands from a scratch tree checked out at the client's default branch, never
from the branch under review: the commands decide whether a branch gets a
cheaper review round, so they are review judgment (ADR-0024 invariant 1). They
come through :func:`cw.codex_fix_loop.gates.plan_cycle_gates`, the same
``detect-gates`` field and ``quality_gates.autofix`` fallback the codex fix
loop uses, run against that tree. The tree must carry its own
``prep_pr_state.py``: the home copy is never consulted.

Only plain ruff ``check``/``format`` commands are runnable
(:func:`parse_ruff_autofix`). They run as a direct argv behind a tool prefix
the caller supplies, never through ``sh -c`` and never through ``uv run``, so
neither the tool binary nor its config can come from the branch. Anything else
refuses ``unsupported_autofix_command`` and the round is a full one.

:func:`run_autofix` imposes no deadline (ADR-0014).
"""

from __future__ import annotations

import shlex
import subprocess
from typing import TYPE_CHECKING, Final, NamedTuple

from cw._git import git_clean_env
from cw.codex_fix_loop.gates import (
    REPO_SCRIPT_CANDIDATES,
    GateScope,
    plan_cycle_gates,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

REFUSE_TRUST_UNAVAILABLE: Final = "trust_unavailable"
REFUSE_NO_AUTOFIX_COMMANDS: Final = "no_autofix_commands"
REFUSE_UNSUPPORTED_AUTOFIX_COMMAND: Final = "unsupported_autofix_command"

#: The session label of the ``detect-gates`` run behind a proof.
_PROOF_SESSION: Final = "autofix-proof"
_RUFF: Final = "ruff"
_RUFF_SUBCOMMANDS: Final = frozenset({"check", "format"})
_UV_RUN: Final = ("uv", "run")
#: Any of these characters in a token is shell control or expansion.
_SHELL_CHARS: Final = frozenset("&;|<>`$")
#: Options that would point ruff at another config, cache or output file.
_FORBIDDEN_LONG: Final = ("--config", "--output-file", "--cache-dir")
_FORBIDDEN_SHORT: Final = frozenset({"c", "o"})
#: ``ruff`` and its subcommand.
_MIN_TOKENS: Final = 2
#: Variables that could route ruff to a worker environment or cache.
_DROPPED_ENV: Final = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "RUFF_CACHE_DIR")
_SCRATCH_ENV: Final = ("TMPDIR", "TMP", "TEMP")


class AutofixCommand(NamedTuple):
    """One gate's autofix: the gate name and the ruff argv after ``ruff``."""

    gate: str
    argv: tuple[str, ...]


def _forbidden(token: str) -> bool:
    """Shell control, or an option (``--config[=x]``, ``-cx``) naming a file."""
    if _SHELL_CHARS.intersection(token):
        return True
    if token.startswith("--"):
        return token.split("=", 1)[0] in _FORBIDDEN_LONG
    return token.startswith("-") and token[1:2] in _FORBIDDEN_SHORT


def parse_ruff_autofix(command: str) -> tuple[str, ...] | None:
    """The ruff argv of *command* after ``ruff``, or ``None`` when not runnable.

    Runnable means ``ruff`` or ``uv run ruff`` (no ``uv run`` option between),
    then ``check`` or ``format``, with no shell-control token and no option
    that names another config, cache or output file.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if any(_forbidden(token) for token in tokens):
        return None
    if tuple(tokens[: len(_UV_RUN)]) == _UV_RUN:
        tokens = tokens[len(_UV_RUN) :]
    if len(tokens) < _MIN_TOKENS or tokens[0] != _RUFF:
        return None
    if tokens[1] not in _RUFF_SUBCOMMANDS:
        return None
    return tuple(tokens[1:])


def trusted_autofix_commands(
    trust_tree: Path, *, ticket_id: str, client: str
) -> tuple[AutofixCommand, ...] | str:
    """The autofix commands of *trust_tree* in detect order, or a refusal token.

    Refuses ``trust_unavailable`` when *trust_tree* has no repo
    ``prep_pr_state.py`` or the gates cannot be planned,
    ``no_autofix_commands`` when no gate declares an autofix, and
    ``unsupported_autofix_command`` when any declared autofix is not runnable.
    """
    if not any((trust_tree / rel).is_file() for rel in REPO_SCRIPT_CANDIDATES):
        return REFUSE_TRUST_UNAVAILABLE
    plan = plan_cycle_gates(trust_tree, GateScope(ticket_id, client, _PROOF_SESSION, 0))
    if plan.why_unavailable is not None:
        return REFUSE_TRUST_UNAVAILABLE
    declared = [(g.name, g.autofix) for g in plan.gates if g.autofix is not None]
    if not declared:
        return REFUSE_NO_AUTOFIX_COMMANDS
    commands: list[AutofixCommand] = []
    for name, command in declared:
        argv = parse_ruff_autofix(command)
        if argv is None:
            return REFUSE_UNSUPPORTED_AUTOFIX_COMMAND
        commands.append(AutofixCommand(name, argv))
    return tuple(commands)


def proof_env(scratch: Path) -> dict[str, str]:
    """The env a proof's tool runs in: no ``GIT_*``, no worker env, no cache.

    ``TMPDIR``, ``TMP`` and ``TEMP`` point at *scratch*, a private dir outside
    the worker's tree, and ``RUFF_NO_CACHE`` keeps ruff from writing a cache
    into the tree it formats.
    """
    env = {k: v for k, v in git_clean_env().items() if k not in _DROPPED_ENV}
    env.update(dict.fromkeys(_SCRATCH_ENV, str(scratch)))
    env["RUFF_NO_CACHE"] = "true"
    return env


def run_autofix(argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> bool:
    """Run *argv* in *cwd*; True only on exit 0. No deadline (ADR-0014)."""
    try:
        result = subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0
