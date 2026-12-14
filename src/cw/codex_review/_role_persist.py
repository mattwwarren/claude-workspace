"""Per-role diagnostics and document persistence for the codex-review package.

Split out of :mod:`cw.codex_review._roles` (#4249, R1) so the role runner
stays a single concern. Both helpers write under the session's diagnostics
bundle dir; neither touches the worktree under review.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.atomic import atomic_write_text
from cw.executor_diagnostics import (
    build_executor_failure,
    diagnostics_bundle_dir,
    persist_diagnostics_bundle,
)
from cw.review_engine.constants import role_slug

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_runner import CodexRunResult
    from cw.executor_diagnostics import ExecutorFailureCategory, ExecutorName
    from cw.review_findings import ReviewerFindingsDocument

_log = logging.getLogger(__name__)


def _persist_codex_role_diagnostics(
    *,
    session_id: str,
    role: str,
    category: ExecutorFailureCategory,
    result: CodexRunResult,
    argv: list[str],
    duration_seconds: float,
    schema_path: Path,
    output_path: Path,
) -> None:
    """Build the typed :class:`ExecutorFailure` and write its diagnostics bundle.

    *category* is classified once by the caller (``_run_codex_role``) and
    threaded through here rather than re-derived via a second
    ``_classify_codex_failure(result)`` call (#1330 item 5).
    """
    failure = build_executor_failure(
        category=category,
        executor_name="codex",
        session_id=session_id,
        # Codex argv is content-free (prompt travels over stdin); the model's
        # own argv_sanitized field_validator leaves it unchanged, kept as raw
        # here for symmetry with the other executors' call sites.
        argv=argv,
        stdout_excerpt=result.stdout,
        stderr_excerpt=result.stderr,
        reviewer_role=role,
        duration_seconds=duration_seconds,
        exit_code=result.returncode,
        structured_output_excerpt=result.output_file_content,
    )
    persist_diagnostics_bundle(
        session_id=session_id,
        role_slug=role_slug(role),
        failure=failure,
        scratch_schema_path=schema_path,
        scratch_output_path=output_path,
    )


def _persist_codex_role_document(
    *,
    session_id: str,
    role: str,
    doc: ReviewerFindingsDocument,
    backend: ExecutorName,
) -> None:
    """Persist *doc* (the full parsed reviewer document) on every success.

    Shared by both reviewer backends: the codex loop in
    :mod:`cw.codex_review._roles` and the Claude confirm loop
    (``cw.claude_review._roles``). *backend* names the caller in the
    persist-failure log (#2808), so a Claude failure is not reported as a
    codex one.

    Modeled directly on
    ``cw.codex_fix_loop.snapshot._persist_cycle_snapshot``'s shape (atomic
    write, never-raise, same bundle dir): fires for every status
    (``ok``/``degraded``/``failed``), not just degraded ones, so a
    degraded/failed reviewer's stated rationale (#2094) survives
    ``run_codex_roles``'s unconditional scratch-dir cleanup instead of being
    thrown away with nothing but the coarse status reaching the sentinel.

    ``<timestamp>`` is a fresh microsecond-precision ``datetime.now(UTC)``
    stamp taken at write time -- the same disambiguation idiom
    ``persist_diagnostics_bundle`` already uses for
    ``<role_slug>-<category>-<timestamp>.json`` (#1330 item 7) -- since no
    cycle number is available on this call path (``_rereview`` calls
    ``run_codex_roles``/``_run_codex_role`` with no ``cycle`` argument).
    """
    bundle = diagnostics_bundle_dir(session_id)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    path = bundle / f"{role_slug(role)}-document-{timestamp}.json"
    try:
        bundle.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, doc.model_dump_json(indent=2))
    except OSError:
        _log.warning(
            "%s review role %r (session %r) document persist failed",
            backend,
            role,
            session_id,
        )
