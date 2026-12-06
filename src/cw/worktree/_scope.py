"""Branch-diff scope measurement and the #1487 scope-mismatch guard.

Measures a worktree's real ``git diff`` against ``origin/<default_branch>``
and corrects a self-reported :class:`~cw.auto_dev_result.AutoDevResult`
``scope`` against it.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING, TypedDict

from cw.auto_dev_result import _PRE_IMPL_STAGES
from cw.config import load_effective_clients
from cw.context_queue_metadata import base_branch_from_context
from cw.models import HOOK_CONTEXT_RELATIVE_PATH, resolve_base_branch
from cw.worktree._git import _checked_out_branch, _run_git

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult

_log = logging.getLogger(__name__)


# git diff --numstat line shape: "<added>\t<removed>\t<file>".
_NUMSTAT_MIN_COLS = 3
# How far a self-reported scope number may drift from the measured one before
# the correction is worth a WARNING. Both-non-zero values within this ratio are
# corrected silently (rounding/whitespace-level noise); anything beyond it — and
# every zero-vs-non-zero pair, which has no meaningful ratio — is the #1393
# fabricated-scope class and gets logged. 2.0 is deliberately loose: the
# observed failure was ~6x on files and ~10x on lines.
_SCOPE_MISMATCH_RATIO_THRESHOLD = 2.0
# Characters git forbids in a ref name (space included); see git-check-ref-format.
_GIT_REF_FORBIDDEN_CHARS = frozenset(" ~^:?*[\\")


def _has_commits_beyond_base(wt_path: Path, default_branch: str) -> bool:
    """Return True iff the worktree has commits beyond origin/<default_branch>.

    Runs git log origin/<default_branch>..HEAD in the worktree cwd. Returns False on
    any failure — conservative default so uncertainty never triggers salvage.

    # Why: salvage is a side-effecting external write. A false positive
    # (salvaging a session with no real commits) is worse than a false
    # negative (missing a salvageable session). Fail safe to False.
    """
    if not wt_path.exists():
        return False
    try:
        result = _run_git(
            "log",
            f"origin/{default_branch}..HEAD",
            "--oneline",
            cwd=wt_path,
            check=False,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False
    return bool(result.stdout.strip())


def _parse_numstat_totals(numstat_output: str) -> tuple[int, int]:
    """Return ``(files, lines)`` totals parsed from ``git diff --numstat`` output.

    *lines* is added + removed. Binary files (rendered as ``-\t-\tpath``) are
    skipped entirely — they have no line count, and counting them as a changed
    file while contributing zero lines would make the two totals disagree about
    the same diff.

    Shared by :func:`compute_branch_diff_scope` and ``branch_git_facts.git_facts``
    so every producer of ``scope.files`` / ``scope.lines_actual`` counts the
    same way (#1487).
    """
    files = 0
    lines = 0
    for line in numstat_output.splitlines():
        parts = line.split("\t")
        if len(parts) >= _NUMSTAT_MIN_COLS:
            with contextlib.suppress(ValueError):  # binary files show '-'
                lines += int(parts[0]) + int(parts[1])
                files += 1
    return files, lines


class _BranchDiffScope(TypedDict):
    branch: str
    merge_base: str
    files: int
    lines_actual: int


def _resolve_merge_base(worktree_path: Path, default_branch: str) -> str | None:
    """Return the merge-base of ``origin/<default_branch>`` and HEAD, or None."""
    try:
        base = _run_git(
            "merge-base",
            f"origin/{default_branch}",
            "HEAD",
            cwd=worktree_path,
            check=False,
        )
    except (OSError, ValueError):  # ValueError: subprocess rejects a NUL in argv
        return None
    if base.returncode != 0:
        return None
    return base.stdout.strip() or None


def compute_branch_diff_scope(
    worktree_path: Path, default_branch: str
) -> _BranchDiffScope | None:
    """Measure a worktree's real diff scope against ``origin/<default_branch>``.

    Resolves the merge-base fresh on every call, so the answer is immune to the
    stale-merge-base inflation that produced #1393's 18-files/1567-lines
    self-report for a 3-file/152-line branch.

    Returns ``None`` — never raises — when the measurement cannot be trusted:
    the path is absent, HEAD is detached or the path is not a worktree,
    ``origin/<default_branch>`` is unresolvable, or git itself cannot run.
    Callers must treat ``None`` as "unverifiable", not as "zero".
    """
    branch = _checked_out_branch(worktree_path) if worktree_path.exists() else None
    if branch is None:
        return None
    merge_base = _resolve_merge_base(worktree_path, default_branch)
    if merge_base is None:
        return None
    try:
        numstat = _run_git(
            "diff",
            "--numstat",
            f"{merge_base}..HEAD",
            cwd=worktree_path,
            check=False,
        )
    except (OSError, ValueError):
        return None
    if numstat.returncode != 0:
        return None
    files, lines_actual = _parse_numstat_totals(numstat.stdout)
    return _BranchDiffScope(
        branch=branch,
        merge_base=merge_base,
        files=files,
        lines_actual=lines_actual,
    )


def _scope_mismatch_is_gross(reported: int, measured: int) -> bool:
    """Return True when *reported* diverges from *measured* enough to warn."""
    if reported == measured:
        return False
    if reported == 0 or measured == 0:
        return True
    return max(reported, measured) / min(reported, measured) > (
        _SCOPE_MISMATCH_RATIO_THRESHOLD
    )


def _reconcile_scope_field(
    field: str,
    *,
    reported: int,
    measured: int,
    result: AutoDevResult,
    measured_branch: str,
) -> int | None:
    """Return the corrected value for one scope field, or None when it already agrees.

    Logs one WARNING per grossly-divergent field. The self-reported vs. measured
    branch names ride along as cross-check context: a self-report measured in the
    wrong tree is the usual root cause, and the operator reading the log needs to
    see it. The branch itself is never written back — this guard owns
    ``scope.files``/``scope.lines_actual`` only.
    """
    if reported == measured:
        return None
    if _scope_mismatch_is_gross(reported, measured):
        _log.warning(
            "scope_mismatch_corrected: ticket=%s field=scope.%s reported=%d "
            "measured=%d (self-reported branch=%s, measured branch=%s)",
            result.ticket_id,
            field,
            reported,
            measured,
            result.branch,
            measured_branch,
        )
    return measured


def scope_stage_measurable(result: AutoDevResult) -> bool:
    """True when *result*'s stage has a branch diff worth measuring (#1487).

    A pre-impl exit (``stage1_*``) has no implementation diff, so its
    self-reported scope is left alone. Shared by :func:`reconcile_result_scope`
    and the reconcile salvage pre-pass (#2641) so the two cannot disagree about
    which results get measured.
    """
    return result.stage_reached not in _PRE_IMPL_STAGES


def reconcile_result_scope(
    result: AutoDevResult,
    *,
    worktree_path: Path | None,
    default_branch: str,
) -> AutoDevResult:
    """Correct a self-reported ``scope`` against the worktree's real git diff (#1487).

    Producers of an :class:`AutoDevResult` report ``scope.files`` /
    ``scope.lines_actual`` from their own accounting, which can be fabricated or
    computed against a stale merge-base (#1393). This measures the branch
    independently via :func:`compute_branch_diff_scope` and overwrites both
    fields when they disagree, WARNING on a gross divergence.

    Fail-open by design — the result is returned unchanged when there is nothing
    to measure against (a pre-impl exit, no worktree, or an unverifiable git
    state). Overwrite-with-WARNING rather than a hard block is safe because no
    downstream consumer gates on these fields: ``dispatch.routing`` reads only
    ``scope.tier``.

    Composed of the guard (:func:`scope_stage_measurable`), the git measurement
    and the git-free :func:`apply_measured_scope`, so a caller that must not run
    git at apply time can measure earlier and apply later (#2641).
    """
    if not scope_stage_measurable(result) or worktree_path is None:
        return result
    measured = compute_branch_diff_scope(worktree_path, default_branch)
    return apply_measured_scope(
        result,
        measured,
        worktree_path=worktree_path,
        default_branch=default_branch,
    )


def apply_measured_scope(
    result: AutoDevResult,
    measured: _BranchDiffScope | None,
    *,
    worktree_path: Path,
    default_branch: str,
) -> AutoDevResult:
    """Overwrite *result*'s scope with an already-taken measurement; never runs git.

    ``measured=None`` means the measurement was unavailable: one
    ``scope_verification_unavailable`` WARNING, and *result* is returned
    unchanged. Otherwise ``scope.files`` / ``scope.lines_actual`` take the
    measured values (WARNING per gross divergence), and *result* itself is
    returned when both already agree. *worktree_path* and *default_branch* only
    label the warning.
    """
    if measured is None:
        _log.warning(
            "scope_verification_unavailable: ticket=%s worktree=%s could not be "
            "measured against origin/%s; self-reported files=%s lines_actual=%s "
            "left uncorrected",
            result.ticket_id,
            worktree_path,
            default_branch,
            result.scope.files,
            result.scope.lines_actual,
        )
        return result

    updates: dict[str, int] = {}
    corrected_files = _reconcile_scope_field(
        "files",
        reported=result.scope.files,
        measured=measured["files"],
        result=result,
        measured_branch=measured["branch"],
    )
    if corrected_files is not None:
        updates["files"] = corrected_files
    # lines_actual is None only at pre-impl stages, which the caller's guard
    # excludes; the check keeps the arithmetic total-typed rather than asserting.
    reported_lines = result.scope.lines_actual
    if reported_lines is not None:
        corrected_lines = _reconcile_scope_field(
            "lines_actual",
            reported=reported_lines,
            measured=measured["lines_actual"],
            result=result,
            measured_branch=measured["branch"],
        )
        if corrected_lines is not None:
            updates["lines_actual"] = corrected_lines

    if not updates:
        return result
    return result.model_copy(update={"scope": result.scope.model_copy(update=updates)})


def _is_plausible_branch(base: str) -> bool:
    """True when *base* could be a git ref name argument (never an option).

    The context is worker-writable, so a base read from it is untrusted input to
    a git argv: a NUL makes ``subprocess`` raise, a leading ``-`` would parse as
    an option. Rejects control characters, whitespace, a leading ``-``, ``..``
    and the characters git forbids in a ref name.
    """
    return (
        base.isprintable()
        and not base.startswith("-")
        and ".." not in base
        and _GIT_REF_FORBIDDEN_CHARS.isdisjoint(base)
    )


def _context_base_branch(worktree_path: Path | None) -> str | None:
    """The merge base the worktree's cw-context names, or ``None`` (RFC 0020 S3a).

    A local read: this module must not import the CLI context reader. Any read
    or parse failure, and any base that cannot be a git ref name argument, is
    ``None``, so the guard falls through to the client default and never
    raises. The worker can edit this file, as it can already shrink its own
    reported scope (the PR records the judgment call).
    """
    if worktree_path is None:
        return None
    try:
        data = json.loads((worktree_path / HOOK_CONTEXT_RELATIVE_PATH).read_text())
    except (OSError, ValueError, RecursionError):
        return None
    base = base_branch_from_context(data if isinstance(data, dict) else None)
    if base is None or not _is_plausible_branch(base):
        return None
    return base


def resolve_scope_guard_default_branch(
    client_name: str,
    *,
    log_context: str,
    worktree_path: Path | None = None,
) -> str:
    """Resolve the merge base *client_name*'s scope is measured against (#1487).

    The worktree's cw-context base (RFC 0020 S3a) when it names one, else the
    client's merge base with no row (its ``default_branch``). Falls back to
    ``"main"`` on any resolution failure — the client key is absent from an
    otherwise-valid ``clients.yaml`` (a silent ``dict.get()`` miss) and a
    config-load failure (malformed YAML, unreadable file, etc. — any exception
    from :func:`cw.config.load_effective_clients`) are both logged identically
    here, so every scope-guard caller gets the same diagnostic breadcrumb
    regardless of which failure occurred. This guard must never cost a caller
    its sentinel over a client-config problem.
    """
    ctx_base = _context_base_branch(worktree_path)
    if ctx_base is not None:
        return ctx_base
    try:
        client_cfg = load_effective_clients().get(client_name)
    except Exception:  # noqa: BLE001 — fail-safe: any config-load error falls back to "main"
        client_cfg = None
    if client_cfg is not None:
        return resolve_base_branch(client_cfg)
    _log.warning(
        "scope_verification_client_unresolved: %s client=%s; measuring against 'main'",
        log_context,
        client_name,
    )
    return "main"
