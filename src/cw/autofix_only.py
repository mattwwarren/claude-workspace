"""Whether a move past the last clean round is only the repo's autofix (#3729).

A finalize gate's declared autofix (``ruff check --fix``, ``ruff format``) can
commit after a converged clean round. Those bytes are not new judgment, so
``cw review converge delta-confirm`` reviews just their diff as a ``delta``
round, but only once :func:`assess_autofix_round` has proved that HEAD's tree
is exactly what the repo's own autofix commands produce from the clean sha.

The proof has two halves.

- :func:`autofix_files` is the git-shape gate, also used by ``verify-tip``: a
  converged ledger with an independent confirm, a clean sha that is an
  ancestor of HEAD, no merge in the span, and a tree that changed. It runs no
  command and reads no repo configuration.
- :func:`assess_autofix_round` then reads the commands, the ``detect-gates``
  script and the tool config from a scratch tree at the client's default
  branch (ADR-0024 invariant 1; the caller passes the branch name), builds
  ruff from that tree's ``uv.lock`` (:func:`uv_locked_ruff`), runs the commands
  over a second scratch tree at the clean sha, and compares ``git write-tree``
  with ``HEAD^{tree}``. The branch head and the live worktree supply nothing
  but the two shas.

Both scratch trees come from
:func:`~cw.stage_verification.impl_type_gate.gate_worktree` under
:func:`~cw.stage_verification.impl_type_gate.gate_root`, removed on every exit
and never pruned repo-wide. The proof runs lock-free, before any ledger
transaction (ADR-0019), with no deadline on a tool (ADR-0014). Every failure
is a typed refusal, logged ``autofix_only_refused``, and the full review round
is the fallback.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from cw import _git
from cw._git import git_clean_env
from cw.autofix_commands import (
    REFUSE_NO_AUTOFIX_COMMANDS,
    REFUSE_TRUST_UNAVAILABLE,
    REFUSE_UNSUPPORTED_AUTOFIX_COMMAND,
    AutofixCommand,
    proof_env,
    run_autofix,
    trusted_autofix_commands,
)
from cw.codex_review import resolve_review_config_source
from cw.review_convergence import (
    AUTOFIX_KIND,
    REJECT_GIT_UNREADABLE,
    ResolutionAssessment,
    ResolutionPlan,
    ResolutionSpec,
    finalize_ready,
    git_stdout_or_none,
    rev_parse_or_none,
)
from cw.review_convergence._merge_tolerance import REJECT_CLEAN_NOT_ANCESTOR
from cw.review_convergence._resolution import REFUSE_LEDGER_NOT_CONFIRMABLE
from cw.review_convergence._tip import has_independent_confirm
from cw.stage_verification.impl_type_gate import gate_root, gate_worktree

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.review_convergence import ConvergenceLedger

__all__ = [
    "AUTOFIX_KIND",
    "REFUSE_AUTOFIX_MISMATCH",
    "REFUSE_AUTOFIX_UNAVAILABLE",
    "REFUSE_CLEAN_NOT_ANCESTOR",
    "REFUSE_EMPTY_AUTOFIX",
    "REFUSE_GIT_UNREADABLE",
    "REFUSE_LEDGER_NOT_CONFIRMABLE",
    "REFUSE_MERGE_IN_SPAN",
    "REFUSE_NO_AUTOFIX_COMMANDS",
    "REFUSE_TOOL_ENV_UNAVAILABLE",
    "REFUSE_TRUST_UNAVAILABLE",
    "REFUSE_UNSUPPORTED_AUTOFIX_COMMAND",
    "SHAPE_REFUSALS",
    "TOOL_CONFIG_PATHS",
    "assess_autofix_round",
    "autofix_files",
    "uv_locked_ruff",
]

_log = logging.getLogger(__name__)

REFUSE_CLEAN_NOT_ANCESTOR: Final = REJECT_CLEAN_NOT_ANCESTOR
REFUSE_GIT_UNREADABLE: Final = REJECT_GIT_UNREADABLE
REFUSE_MERGE_IN_SPAN: Final = "merge_in_span"
REFUSE_EMPTY_AUTOFIX: Final = "empty_autofix"
REFUSE_TOOL_ENV_UNAVAILABLE: Final = "tool_env_unavailable"
REFUSE_AUTOFIX_UNAVAILABLE: Final = "autofix_unavailable"
REFUSE_AUTOFIX_MISMATCH: Final = "autofix_mismatch"

#: Refusals that say the move is not plain commits at all; ``delta-confirm``
#: never appends them to the resolution refusal.
SHAPE_REFUSALS: Final = frozenset(
    {
        REFUSE_LEDGER_NOT_CONFIRMABLE,
        REFUSE_CLEAN_NOT_ANCESTOR,
        REFUSE_GIT_UNREADABLE,
        REFUSE_MERGE_IN_SPAN,
    }
)

#: The closed set of tool-config files copied from the default branch over
#: the clean tree before the commands run, and restored after.
TOOL_CONFIG_PATHS: Final = ("pyproject.toml", "ruff.toml", ".ruff.toml")

_TRUST_PREFIX: Final = "cw-autofix-trust-"
_FILES_PREFIX: Final = "cw-autofix-files-"
_TMP_PREFIX: Final = "cw-autofix-tmp-"
_LEFTOVER: Final = "autofix_proof_worktree_leftover"
_UV_SYNC: Final = ("sync", "--frozen", "--no-install-project")
_UV_DROPPED_ENV: Final = (
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
    "UV_NO_SYNC",
    "UV_FROZEN",
)


@dataclass(frozen=True)
class _Proved:
    """The tree the default branch's autofix writes from the clean sha."""

    tree: str


def _refused(reason: str, ticket_id: str) -> ResolutionAssessment:
    _log.warning("autofix_only_refused ticket=%s reason=%s", ticket_id, reason)
    return ResolutionAssessment(None, reason)


def _span_trees(worktree: Path, clean: str, head_sha: str) -> tuple[str, str] | str:
    """``(clean tree, head tree)`` of a merge-free span, or the refusal."""
    merges = git_stdout_or_none(
        worktree, ["rev-list", "--merges", f"{clean}..{head_sha}"]
    )
    if merges is None:
        return REFUSE_GIT_UNREADABLE
    if merges.strip():
        return REFUSE_MERGE_IN_SPAN
    clean_tree = rev_parse_or_none(worktree, f"{clean}^{{tree}}")
    head_tree = rev_parse_or_none(worktree, f"{head_sha}^{{tree}}")
    if clean_tree is None or head_tree is None:
        return REFUSE_GIT_UNREADABLE
    return clean_tree, head_tree


def _span_shape(
    ledger: ConvergenceLedger, worktree: Path, head_sha: str
) -> tuple[str, str, str] | str:
    """``(clean sha, clean tree, head tree)``, or the shape refusal."""
    clean = ledger.last_clean_sha
    if (
        clean is None
        or not finalize_ready(ledger)
        or not has_independent_confirm(ledger)
        or head_sha == clean
    ):
        return REFUSE_LEDGER_NOT_CONFIRMABLE
    if _git.is_ancestor(worktree, clean, head_sha) is not True:
        return REFUSE_CLEAN_NOT_ANCESTOR
    trees = _span_trees(worktree, clean, head_sha)
    if isinstance(trees, str):
        return trees
    if trees[0] == trees[1]:
        return REFUSE_EMPTY_AUTOFIX
    return clean, *trees


def _changed(worktree: Path, old: str, new: str) -> tuple[str, ...] | None:
    argv = ["diff", "--name-only", "-z", "--no-renames", old, new]
    out = git_stdout_or_none(worktree, argv)
    if out is None:
        return None
    return tuple(sorted({path for path in out.split("\0") if path}))


def autofix_files(
    ledger: ConvergenceLedger, worktree: Path, head_sha: str
) -> tuple[str, ...] | None:
    """The paths changed since the clean round, when the move may be autofix.

    The git-shape gate only: ``None`` whenever :func:`assess_autofix_round`
    would refuse before running anything. Runs no command.
    """
    shape = _span_shape(ledger, worktree, head_sha)
    if isinstance(shape, str):
        return None
    clean_tree, head_tree = shape[1], shape[2]
    return _changed(worktree, clean_tree, head_tree) or None


def _outside(entry: str, worktree: Path) -> bool:
    try:
        return not Path(entry).resolve().is_relative_to(worktree.resolve())
    except OSError:
        return False


def uv_locked_ruff(trust_tree: Path, worktree: Path) -> tuple[str, ...] | None:
    """Ruff installed from *trust_tree*'s ``uv.lock``, as an argv prefix.

    Runs ``uv sync --frozen --no-install-project`` in *trust_tree* into its
    own ``.venv``, with a ``uv`` found on a PATH that skips every entry under
    the live *worktree*, and the worker's environment variables removed.
    ``None`` when there is no lock, no such ``uv``, the sync fails or ruff is
    not installed. No deadline (ADR-0014).
    """
    if not (trust_tree / "uv.lock").is_file():
        return None
    entries = os.environ.get("PATH", "").split(os.pathsep)
    path = os.pathsep.join(e for e in entries if e and _outside(e, worktree))
    uv = shutil.which("uv", path=path)
    if uv is None:
        return None
    venv = trust_tree / ".venv"
    env = {k: v for k, v in git_clean_env().items() if k not in _UV_DROPPED_ENV}
    env["UV_PROJECT_ENVIRONMENT"] = str(venv)
    with tempfile.TemporaryDirectory(prefix=_TMP_PREFIX, dir=gate_root()) as tmp:
        env.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), tmp))
        try:
            result = subprocess.run(
                [uv, *_UV_SYNC],
                cwd=trust_tree,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
        except OSError:
            return None
    ruff = venv / "bin" / "ruff"
    if result.returncode != 0 or not ruff.is_file() or not os.access(ruff, os.X_OK):
        return None
    return (str(ruff),)


def _overlay_config(trust_tree: Path, files_tree: Path) -> bool:
    """Copy the default branch's tool config over *files_tree*; any present."""
    for rel in TOOL_CONFIG_PATHS:
        source, target = trust_tree / rel, files_tree / rel
        if source.is_file():
            target.write_bytes(source.read_bytes())
        else:
            target.unlink(missing_ok=True)
    return any((files_tree / rel).is_file() for rel in TOOL_CONFIG_PATHS)


def _restore_config(files_tree: Path, clean: str) -> bool:
    """Put the clean sha's tool config back; False when git cannot."""
    for rel in TOOL_CONFIG_PATHS:
        listed = git_stdout_or_none(
            files_tree, ["ls-tree", "--name-only", clean, "--", rel]
        )
        if listed is None:
            return False
        if not listed.strip():
            (files_tree / rel).unlink(missing_ok=True)
            continue
        restore = ["restore", f"--source={clean}", "--worktree", "--staged", "--", rel]
        if git_stdout_or_none(files_tree, restore) is None:
            return False
    return True


def _autofixed_tree(
    files_tree: Path,
    clean: str,
    commands: tuple[AutofixCommand, ...],
    prefix: tuple[str, ...],
) -> str | None:
    """Run *commands* over *files_tree* and write its tree; ``None`` on failure."""
    with tempfile.TemporaryDirectory(prefix=_TMP_PREFIX, dir=gate_root()) as tmp:
        env = proof_env(Path(tmp))
        for command in commands:
            if not run_autofix((*prefix, *command.argv), files_tree, env):
                return None
    if not _restore_config(files_tree, clean):
        return None
    if git_stdout_or_none(files_tree, ["add", "-A"]) is None:
        return None
    tree = git_stdout_or_none(files_tree, ["write-tree"])
    return None if tree is None else tree.strip() or None


def _prove(
    worktree: Path,
    trust_commit: str,
    clean: str,
    *,
    ticket_id: str,
    client: str,
    build_tool_env: Callable[[Path, Path], tuple[str, ...] | None],
) -> _Proved | str:
    """The autofixed tree of *clean*, or a proof refusal token."""
    with gate_worktree(
        worktree,
        trust_commit,
        root=gate_root(),
        ticket=ticket_id,
        prefix=_TRUST_PREFIX,
        leftover=_LEFTOVER,
    ) as trust_tree:
        commands = trusted_autofix_commands(
            trust_tree, ticket_id=ticket_id, client=client
        )
        if isinstance(commands, str):
            return commands
        prefix = build_tool_env(trust_tree, worktree)
        if prefix is None:
            return REFUSE_TOOL_ENV_UNAVAILABLE
        with gate_worktree(
            worktree,
            clean,
            root=gate_root(),
            ticket=ticket_id,
            prefix=_FILES_PREFIX,
            leftover=_LEFTOVER,
        ) as files_tree:
            if not _overlay_config(trust_tree, files_tree):
                return REFUSE_TRUST_UNAVAILABLE
            tree = _autofixed_tree(files_tree, clean, commands, prefix)
    return REFUSE_AUTOFIX_UNAVAILABLE if tree is None else _Proved(tree)


def _prove_on_default(
    worktree: Path,
    default_branch: str,
    clean: str,
    *,
    ticket_id: str,
    client: str,
    build_tool_env: Callable[[Path, Path], tuple[str, ...] | None],
) -> _Proved | str:
    """:func:`_prove` at *default_branch*'s pinned commit; a failed add refuses."""
    source = resolve_review_config_source(worktree, default_branch)
    if source.commit is None:
        return REFUSE_TRUST_UNAVAILABLE
    try:
        return _prove(
            worktree,
            source.commit,
            clean,
            ticket_id=ticket_id,
            client=client,
            build_tool_env=build_tool_env,
        )
    except (subprocess.CalledProcessError, OSError):
        return REFUSE_TRUST_UNAVAILABLE


def assess_autofix_round(
    ledger: ConvergenceLedger,
    worktree: Path,
    *,
    head_sha: str,
    default_branch: str,
    ticket_id: str,
    client: str,
    build_tool_env: Callable[[Path, Path], tuple[str, ...] | None] | None = None,
) -> ResolutionAssessment:
    """Plan an autofix delta round over *head_sha*, or refuse with a token.

    *default_branch* is the client's ``default_branch`` name: the commands,
    script and tool config are read from it and nowhere else. The plan's spec
    has kind ``autofix``, the clean tree as ``conflicted_tree``, HEAD's tree
    as ``resolved_tree`` and no merge or branch context. *build_tool_env*
    (the trust tree, the live worktree) gives the ruff argv prefix; ``None``
    is :func:`uv_locked_ruff`, looked up at call time.
    """
    shape = _span_shape(ledger, worktree, head_sha)
    if isinstance(shape, str):
        return _refused(shape, ticket_id)
    clean, clean_tree, head_tree = shape
    paths = _changed(worktree, clean_tree, head_tree)
    if paths is None:
        return _refused(REFUSE_GIT_UNREADABLE, ticket_id)
    proved = _prove_on_default(
        worktree,
        default_branch,
        clean,
        ticket_id=ticket_id,
        client=client,
        build_tool_env=uv_locked_ruff if build_tool_env is None else build_tool_env,
    )
    if isinstance(proved, str):
        return _refused(proved, ticket_id)
    if proved.tree != head_tree:
        return _refused(REFUSE_AUTOFIX_MISMATCH, ticket_id)
    spec = ResolutionSpec(
        merge="",
        conflicted_tree=clean_tree,
        resolved_tree=head_tree,
        reviewed_sha=head_sha,
        branch_base="",
        branch_tip="",
        paths=paths,
        kind=AUTOFIX_KIND,
    )
    _log.info(
        "autofix_only_proved ticket=%s head=%s paths=%d",
        ticket_id,
        head_sha,
        len(paths),
    )
    return ResolutionAssessment(ResolutionPlan(spec, merges=()), None)
