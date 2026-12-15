"""Per-role codex execution and failure classification for the codex-review package.

Runs each selected reviewer role as a generic ``codex exec`` call under one
shared wall-clock deadline (Comment 3, #1236), writing an OpenAI strict-mode
schema and reading back the ``-o`` output document. Classifies every failure
into the fine-grained #1239 diagnostics taxonomy, persists a typed diagnostics
bundle, and maps back to the coarse ``ReviewerRunFailure.reason`` vocabulary.

``time`` and ``uuid`` are imported at module scope here (not via ``from``) so
tests can monkeypatch ``cw.codex_review._roles.time.monotonic`` /
``cw.codex_review._roles.uuid.uuid4``.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple

from cw.backend_mcp_config import declared_server_names
from cw.codex_review._audit_events import (
    _TURN_COMPLETED,
    _TURN_FAILED,
    _extract_terminal_error_message,
    _parse_codex_audit_events,
)
from cw.codex_review._const import (
    _AUDIT_ARGV_FLAGS,
    _CATEGORY_TO_REASON,
    _MIN_ROLE_TIMEOUT_SECONDS,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_ERROR,
    CODEX_INPUT_TOO_LARGE,
    CODEX_MODEL_CAPACITY,
    _exec_policy_argv,
    _is_spawn_error,
    _lean_profile_argv,
    format_input_sizes,
)
from cw.codex_review._context import (
    PLAN_REVIEWER_ROLE,
    PLAN_SOUNDNESS_REVIEWER_ROLE,
    _parse_reviewer_document,
)
from cw.codex_review._role_persist import (
    _persist_codex_role_diagnostics,
    _persist_codex_role_document,
)
from cw.codex_runner import relabeled
from cw.config import state_dir
from cw.models.orchestrator_config.constants import CODEX_BACKEND
from cw.openai_strict_schema import to_openai_strict_schema
from cw.read_only_guard import READ_ONLY_ROLE_WROTE, ReadOnlyTurnRefusedError
from cw.review_engine.constants import role_slug
from cw.review_findings import (
    ReviewerFindingsDocument,
    ReviewerRunFailure,
    ReviewerRunMetrics,
    _best_effort_discarded_tally,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import Protocol

    from cw.codex_runner import CodexRunner, CodexRunResult
    from cw.executor_diagnostics import ExecutorFailureCategory, ExecutorName
    from cw.read_only_guard import ReadOnlyTurnGuard, TurnOwner
    from cw.review_findings import RejectedFinding

    #: A role-output parser with :func:`_parse_reviewer_document`'s contract.
    _DocumentParser = Callable[
        [str | None],
        tuple[ReviewerFindingsDocument, list[RejectedFinding]] | None,
    ]

    class _DocumentPersister(Protocol):
        """A role-document persister shaped like ``_persist_codex_role_document``."""

        def __call__(
            self,
            *,
            session_id: str,
            role: str,
            doc: ReviewerFindingsDocument,
            backend: ExecutorName,
        ) -> None: ...


_log = logging.getLogger(__name__)

#: Filesystem-safe slug for a reviewer role name. One definition, shared with
#: the engine manifest loader through the light constants module (#3216).
_slug = role_slug
# Plan stations share the role runner but are a separate, unchanged launch
# lane; every ordinary review/confirm/re-review role uses the fixed profile.
_PLAN_STATION_ROLES = frozenset({PLAN_REVIEWER_ROLE, PLAN_SOUNDNESS_REVIEWER_ROLE})

# clap-style "you passed a flag I don't know" phrasings. An older codex-cli
# that predates --json/--ephemeral rejects the whole invocation with one of
# these plus the offending flag name; both must be present before
# _run_codex_role degrades and retries (see _is_audit_flag_rejection).
_FLAG_REJECTION_MARKERS = (
    "unexpected argument",
    "unrecognized argument",
    "unrecognized option",
    "unknown argument",
    "unknown option",
)

# A healthy ``codex exec --json`` stream ends on one of these. Anything else
# (or nothing at all) means the stream was truncated or never produced. Built
# from _audit_events's own wire-name constants so the two modules cannot drift
# on codex's terminal-event vocabulary (#1710 review finding).
_TERMINAL_EVENTS = frozenset({_TURN_COMPLETED, _TURN_FAILED})

# The one phrase observed in a real provider-capacity refusal (#1836): codex
# exits 1 with a terminal turn.failed whose error.message reads "Selected model
# is at capacity. Please try a different model." Deliberately this single
# narrow substring and not a marker tuple ("rate limit", "overloaded", ...):
# the wording is codex/provider-controlled and unobserved beyond this one
# capture, and every phrase added here converts some class of permanent
# failure into an auto-retried one. A false negative is safe — the role parks
# as CODEX_ERROR, exactly today's behavior.
_MODEL_CAPACITY_MARKER = "at capacity"

# The marker of a prompt-size rejection (#2864), quoted from the ticket's
# observed message ``input_too_large: actual_chars 1379349 > max_chars
# 1048576``. Its production channel is unverified, so it is looked for in the
# terminal ``turn.failed`` message first and then in stderr, never in raw
# stdout. A miss is safe: the role stays CODEX_ERROR, today's behavior.
_INPUT_TOO_LARGE_MARKER = "input_too_large"
# The two sizes of that message, parsed best effort: a marker without them
# still reclassifies, with an empty detail.
_INPUT_SIZE_PATTERN = re.compile(r"actual_chars\s+(\d+)\s*>\s*max_chars\s+(\d+)")


def _codex_scratch_dir(session_id: str) -> Path:
    """Return (creating if needed) a per-run scratch dir under ``state_dir()``.

    Snap-confined codex cannot read ``/tmp`` (snap private tmp namespace), so
    schema/output file paths handed to ``codex exec --output-schema ... -o ...``
    MUST live under the user's home tree. This replaces the ``executor.py`` codex
    path's former ``tempfile.TemporaryDirectory()`` (which resolves under
    ``/tmp`` on this host) with a directory under ``state_dir()``.
    """
    scratch = state_dir() / "codex-review" / session_id
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def _reasoning_effort_argv(reasoning_effort: str | None) -> list[str]:
    """Return the ``-c model_reasoning_effort=<value>`` pin, or nothing.

    Shared by the reviewer and fix-cycle argv builders so every invocation in
    one review runs at the same depth. A ``-c`` override beats
    ``~/.codex/config.toml``; ``None`` emits nothing, so the effort the
    developer's codex configuration sets (or codex's built-in default) applies.
    """
    if reasoning_effort is None:
        return []
    return ["-c", f"model_reasoning_effort={reasoning_effort}"]


def _build_generic_codex_argv(
    *,
    model: str | None,
    reasoning_effort: str | None,
    schema_path: Path | None = None,
    output_path: Path | None = None,
    lean_profile: bool = True,
) -> list[str]:
    """Return the generic ``codex exec`` argv (no ``review``/``--base``).

    *schema_path* and *output_path* add ``--output-schema`` and ``-o`` only when
    set. The one-turn engine round (#4332) leaves both unset: its skill writes
    the summary file itself, so codex has no output document to constrain or
    capture.

    cw passes no ``--sandbox`` (#4253): the turn runs in the sandbox the
    developer's codex configuration selects. Every reviewer input is inlined
    into the prompt over stdin, and the read-only guard verifies the checkout
    after the turn. The headless ``-c approval_policy=never`` override comes
    from the shared seam :func:`~cw.codex_review._const._exec_policy_argv`.

    ``--json`` + ``--ephemeral`` (#1710): the former makes codex print its
    run as a JSONL event stream on stdout (parsed by ``_audit_events`` into
    per-role telemetry), the latter stops a one-shot reviewer invocation from
    persisting a resumable session file under ``~/.codex/sessions``. Both are
    unconditional and independent of the ``-o`` document, which is still
    written normally. They are inserted before ``--output-schema`` so the
    trailing ``-m <model>`` append contract stays intact. The optional
    reasoning-effort pin (:func:`_reasoning_effort_argv`) sits in the same
    pre-schema slot for the same reason. The lean profile block (#1711,
    ``_lean_profile_argv``) sits between the policy pair and ``--json``,
    followed by a ``-c mcp_servers.<name>.enabled=false`` for each MCP server
    the user and system codex layers declare: ``-c mcp_servers={}`` alone
    leaves them enabled. A declared name ``-c`` cannot address raises
    ``TrackerIoConfigError``. ``lean_profile`` is false for the two
    plan-station roles, which use this shared runner without belonging to the
    reviewer-profile rollout, and for the one-turn engine turn, which runs the
    skill on the developer's configuration.
    """
    lean: list[str] = []
    if lean_profile:
        # Deferred: cw.tracker_io imports cw.codex_review at module top.
        from cw.tracker_io._argv import _disable_others

        lean = [
            *_lean_profile_argv(),
            *_disable_others("", declared_server_names(CODEX_BACKEND) or ()),
        ]
    # Approval override: one seam, see _const._exec_policy_argv.
    argv = [
        "codex",
        "exec",
        *_exec_policy_argv(),
        *lean,
        *_AUDIT_ARGV_FLAGS,
        *_reasoning_effort_argv(reasoning_effort),
    ]
    if schema_path is not None:
        argv += ["--output-schema", str(schema_path)]
    if output_path is not None:
        argv += ["-o", str(output_path)]
    if model:
        argv += ["-m", model]
    return argv


def _parse_codex_output[T](
    content: str | None, *, validator: Callable[[object], T]
) -> tuple[T | None, ExecutorFailureCategory | None]:
    """Parse codex output into *validator*'s document, or classify the failure.

    Returns ``(model, None)`` for valid content and ``(None, category)``
    otherwise. Keeping the JSON parsing and validation here lets each codex
    output consumer use the same failure taxonomy without hard-coding the
    document model, and lets a consumer that needs the model parse once (#3432).
    """
    if content is None:
        return None, "missing_output"
    if not content.strip():
        return None, "empty_output"
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, RecursionError):
        return None, "invalid_json"
    try:
        model = validator(data)
    except RecursionError:
        return None, "invalid_json"
    except ValueError:
        return None, "schema_mismatch"
    return model, None


def _classify_codex_output(
    content: str | None, *, validator: Callable[[object], object]
) -> ExecutorFailureCategory | None:
    """Classify codex output, using *validator* for its target document.

    ``None`` means the content is valid for the target document; see
    :func:`_parse_codex_output` for the taxonomy.
    """
    return _parse_codex_output(content, validator=validator)[1]


def _classify_codex_output_failure(content: str | None) -> ExecutorFailureCategory:
    """Classify an unparseable codex ``-o`` output into a typed category (#1239).

    Split from :func:`_classify_codex_failure` to keep both under the PLR0911
    return cap. Only called once the process exited 0, so the output itself is
    the sole failure source: ``missing_output`` / ``empty_output`` /
    ``invalid_json`` / ``schema_mismatch``. A genuinely valid document never
    reaches here (the caller returned it), so the final return is unreachable.
    """
    return (
        _classify_codex_output(
            content, validator=ReviewerFindingsDocument.model_validate
        )
        or "schema_mismatch"
    )  # pragma: no cover — valid output is handled first


def _classify_codex_failure(result: CodexRunResult) -> ExecutorFailureCategory:
    """Map a failed :class:`CodexRunResult` to a typed failure category (#1239).

    The single source of truth ``_run_codex_role`` delegates to (#1330 item 5)
    for the timed_out -> returncode -> output-parse ordering, refining the
    coarse ``ReviewerRunFailure.reason`` into the finer diagnostics taxonomy: a
    non-zero exit is split into ``spawn_error`` (codex binary missing) vs
    ``nonzero_exit``, and an unparseable output is delegated to
    :func:`_classify_codex_output_failure`.
    """
    if result.timed_out:
        return "timeout"
    if _is_spawn_error(result):
        return "spawn_error"
    if result.returncode != 0:
        return "nonzero_exit"
    return _classify_codex_output_failure(result.output_file_content)


def _is_audit_flag_rejection(result: CodexRunResult) -> bool:
    """True when *result* looks like codex rejecting ``--json``/``--ephemeral``.

    A codex-cli older than the one this feature was built against does not know
    these two flags and refuses the whole invocation, which would otherwise turn
    an observability upgrade into a total loss of review coverage. This narrow
    predicate gates a single degrade-and-retry in :func:`_run_codex_role`.

    Both conditions are required: stderr must carry a clap-style rejection
    marker **and** name one of the two flags we actually added. An unrelated
    non-zero exit whose stderr merely says "unrecognized" for some other reason
    must not be retried, and neither must one that only echoes our argv back.

    This is a heuristic — no capture of a real older codex-cli's exact wording
    was available (Deferred Premise 2, #1710). A false negative is safe: the
    role fails exactly as it did before this ticket, which is today's behavior
    for any ``nonzero_exit``.
    """
    if result.timed_out or result.returncode == 0:
        return False
    lowered = result.stderr.lower()
    return any(marker in lowered for marker in _FLAG_REJECTION_MARKERS) and any(
        flag in result.stderr for flag in _AUDIT_ARGV_FLAGS
    )


def _is_model_capacity_error(result: CodexRunResult) -> bool:
    """True when *result*'s terminal ``turn.failed`` reports a capacity blip.

    Sibling of :func:`_is_audit_flag_rejection` in shape and philosophy — a
    narrow, false-negative-safe content sniff over a ``CodexRunResult`` — but
    it gates a *reason* reclassification rather than a retry of the
    invocation: a provider momentarily out of capacity is definitionally
    transient, so it must reach ``Blocker.retry_eligible`` as
    :data:`CODEX_MODEL_CAPACITY` instead of parking the ticket as the generic,
    non-transient ``CODEX_ERROR`` (#1836).

    Read strictly off the parsed JSONL stream's terminal ``error.message``,
    never off raw stdout or stderr: a reviewer document (or a log line) that
    merely mentions the phrase must not make a permanent failure look
    retry-eligible.

    Known blind spot, matching today's behavior rather than regressing it: a
    capacity failure surfacing only on :func:`_run_codex_role`'s
    degrade-and-retry invocation — where :func:`_is_audit_flag_rejection`
    stripped ``--json``, so codex emits no event stream — is invisible to this
    sniff and falls back to ``CODEX_ERROR``. No code change covers that
    without a stderr sniff whose real wording nobody has captured.
    """
    if result.timed_out or result.returncode == 0:
        return False
    message = _extract_terminal_error_message(result.stdout)
    return message is not None and _MODEL_CAPACITY_MARKER in message.lower()


def _input_too_large(result: CodexRunResult) -> str | None:
    """The detail of a prompt-size rejection in *result*, or ``None`` (#2864).

    Sibling of :func:`_is_model_capacity_error`: a narrow sniff over a
    non-zero, non-timed-out exit that reclassifies the coarse reason to
    :data:`CODEX_INPUT_TOO_LARGE`. The terminal ``turn.failed`` message is
    searched first, then ``stderr``; raw stdout never is, so a reviewer
    document that mentions the phrase cannot turn into a rejection.

    Returns ``"actual_chars=<n> max_chars=<m>"`` when the message carries both
    sizes, ``""`` when it carries only the marker, and ``None`` when there is
    no rejection at all.
    """
    if result.timed_out or result.returncode == 0:
        return None
    for text in (_extract_terminal_error_message(result.stdout), result.stderr):
        if text is None or _INPUT_TOO_LARGE_MARKER not in text:
            continue
        sizes = _INPUT_SIZE_PATTERN.search(text)
        if sizes is None:
            return ""
        return format_input_sizes(sizes.group(1), sizes.group(2))
    return None


def _refined_nonzero_reason(result: CodexRunResult) -> tuple[str | None, str]:
    """The reason override and detail for a ``nonzero_exit`` failure.

    ``(CODEX_MODEL_CAPACITY, "")`` for a capacity blip (#1836),
    ``(CODEX_INPUT_TOO_LARGE, <sizes or "">)`` for a prompt-size rejection
    (#2864), and ``(None, "")`` to keep the mapped reason. Split out of
    :func:`_run_codex_role` to keep it under the complexity limits.
    """
    if _is_model_capacity_error(result):
        return CODEX_MODEL_CAPACITY, ""
    detail = _input_too_large(result)
    if detail is not None:
        return CODEX_INPUT_TOO_LARGE, detail
    return None, ""


def _process_failure_reason(result: CodexRunResult) -> str:
    """The failure reason of a timed-out or non-zero codex *result*.

    Classify, map through ``_CATEGORY_TO_REASON``, then refine a
    ``nonzero_exit`` to a capacity or input-too-large reason. Shared by the
    engine aggregation turn and the one-turn engine round; :func:`_run_codex_role`
    keeps its own sequence because it also needs the category and the detail.
    """
    category = _classify_codex_failure(result)
    reason = _CATEGORY_TO_REASON[category]
    if category == "nonzero_exit":
        refined, _ = _refined_nonzero_reason(result)
        reason = refined or reason
    return reason


def _run_codex_with_audit_degrade(
    runner: CodexRunner,
    worktree: Path,
    argv: list[str],
    timeout_seconds: int | None,
    stdin: str,
    *,
    guard: ReadOnlyTurnGuard,
) -> tuple[CodexRunResult, list[str]]:
    """Run *argv* once, retried once without the audit flags on a rejection.

    The retry fires only for an ordinary non-zero exit (never a timeout or a
    spawn error) whose stderr is :func:`_is_audit_flag_rejection`. Returns the
    final result and the argv that actually ran, so a caller's diagnostics name
    the stripped invocation after a retry. Shared by :func:`_run_codex_role`
    and the engine aggregation turn (#3432).

    *guard* (#4249) brackets both attempts with one before-snapshot, so the
    retry never sees the first attempt's writes as pre-existing dirt. Its
    ``verify`` runs in a ``finally``: a refusal outranks the turn's result or
    exception and propagates as ``ReadOnlyTurnRefusedError``.
    """
    guard.before()
    try:
        result = runner.run(worktree, argv, timeout_seconds, stdin=stdin)
        if (
            not result.timed_out
            and result.returncode != 0
            and _classify_codex_failure(result) == "nonzero_exit"
            and _is_audit_flag_rejection(result)
        ):
            argv = [flag for flag in argv if flag not in _AUDIT_ARGV_FLAGS]
            result = runner.run(worktree, argv, timeout_seconds, stdin=stdin)
    finally:
        guard.verify()
    return result, argv


def _guard_refusal(
    role: str, exc: ReadOnlyTurnRefusedError, duration: float
) -> tuple[None, ReviewerRunFailure, ReviewerRunMetrics, list[RejectedFinding]]:
    """A role the read-only guard refused: nothing parsed, metrics carry duration."""
    _log.warning("codex review role refused: role=%s reason=%s", role, exc.reason)
    return (
        None,
        ReviewerRunFailure(role=role, reason=exc.reason, detail=exc.details),
        _parse_codex_audit_events("", duration_seconds=duration),
        [],
    )


def _mcp_config_refusal(
    role: str, session_id: str, exc: ValueError
) -> tuple[None, ReviewerRunFailure, ReviewerRunMetrics, list[RejectedFinding]]:
    """A role whose lean argv could not disable a declared MCP server (#4253).

    Nothing ran, so there is no stream and no diagnostics bundle. The
    exception message names the server.
    """
    _log.warning(
        "codex review role %r (session %r) not launched: %s: %s",
        role,
        session_id,
        CODEX_ERROR,
        exc,
    )
    return (
        None,
        ReviewerRunFailure(role=role, reason=CODEX_ERROR, detail=str(exc)),
        _parse_codex_audit_events("", duration_seconds=0.0),
        [],
    )


def _run_codex_role(
    *,
    runner: CodexRunner,
    worktree: Path,
    role: str,
    prompt: str,
    model: str | None,
    reasoning_effort: str | None,
    timeout_seconds: int | None,
    scratch_dir: Path,
    session_id: str,
    output_schema: dict[str, Any] | None = None,
    parser: _DocumentParser | None = None,
    persist: _DocumentPersister | None = None,
    owner: TurnOwner,
) -> tuple[
    ReviewerFindingsDocument | None,
    ReviewerRunFailure | None,
    ReviewerRunMetrics,
    list[RejectedFinding],
]:
    """Run one role; return ``(document, failure, metrics, rejected)``.

    *owner* (#4249) guards the turn: a write (or an unverifiable after-state)
    fails the role with ``read_only_role_wrote``, and a before-snapshot that
    cannot be read fails it with ``codex_error`` before launch. Either failure
    carries the guard's details; nothing is parsed or persisted.

    *output_schema*, *parser* and *persist* (#4246) replace the shared strict
    schema, :func:`_parse_reviewer_document` and
    :func:`_persist_codex_role_document` for a role with its own output
    document (the codex Plan Reviewer station); ``None`` keeps each default.

    ``rejected`` (#2029) holds the ``findings[]`` items that could not become a
    :class:`Finding`, rescued out so their siblings survive; it is empty on
    every failure branch, where there is no document to have rescued them from.
    A schema-mismatch failure instead records a best-effort tally of what the
    unusable payload was claiming on the ``ReviewerRunFailure`` itself — the
    only trace that remains once no per-finding record is possible.

    Exactly one of ``document``/``failure`` is set. ``metrics`` is always set
    (#1710): the audit telemetry parsed from the ``codex exec --json`` stream,
    degrading to all-defaults when no parseable stream was produced. It is
    returned on both branches — a role that failed mid-run still has telemetry
    worth recording.

    Logs each failure mode (timeout, non-zero exit, missing/malformed output)
    via ``_log.warning`` before constructing the ``ReviewerRunFailure``, and
    persists a typed diagnostics bundle (classified into the finer #1239
    taxonomy) under ``session_id``'s diagnostics dir on every failure branch
    where codex ran. A guard refusal and an MCP server name the lean profile
    cannot disable (#4253, ``codex_error``) launch nothing, so they write no
    bundle.

    Degrade-and-retry (#1710): when the first invocation fails specifically
    because codex did not recognize ``--json``/``--ephemeral``
    (:func:`_is_audit_flag_rejection`), the two flags are stripped from
    ``argv`` and the role is run **once** more, so an older codex-cli loses the
    audit stream rather than the review itself. The retry's result replaces the
    first for every downstream step, and ``argv`` is reassigned in place so a
    subsequent failure's diagnostics name what actually ran. Every other
    failure — a timeout, a spawn error, an ordinary non-zero exit — falls
    through to the pre-existing path untouched.
    """
    slug = _slug(role)
    schema_path = scratch_dir / f"{slug}-schema.json"
    output_path = scratch_dir / f"{slug}-output.json"
    schema = output_schema or to_openai_strict_schema(
        ReviewerFindingsDocument.model_json_schema()
    )
    parse = parser or _parse_reviewer_document
    persist_document = persist or _persist_codex_role_document
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    # Deferred: cw.tracker_io imports cw.codex_review at module top.
    from cw.tracker_io._argv import TrackerIoConfigError

    try:
        argv = _build_generic_codex_argv(
            model=model,
            reasoning_effort=reasoning_effort,
            schema_path=schema_path,
            output_path=output_path,
            lean_profile=role not in _PLAN_STATION_ROLES,
        )
    except TrackerIoConfigError as exc:
        return _mcp_config_refusal(role, session_id, exc)
    start = time.monotonic()
    try:
        result, argv = _run_codex_with_audit_degrade(
            runner,
            worktree,
            argv,
            timeout_seconds,
            prompt,
            guard=owner.guard(worktree, role),
        )
    except ReadOnlyTurnRefusedError as exc:
        return _guard_refusal(role, exc, time.monotonic() - start)
    # Exactly two time.monotonic() reads per call, retry or not (a retry is a
    # second subprocess, not a second clock read) — so *duration* is total wall
    # time across both invocations when one happened. The invariant is asserted
    # by the _Clock-driven tests in tests/test_codex_review_roles.py.
    duration = time.monotonic() - start
    metrics = _parse_codex_audit_events(result.stdout, duration_seconds=duration)

    if not result.timed_out and result.returncode == 0:
        parsed = parse(result.output_file_content)
        if parsed is not None:
            doc, rejected = parsed
            persist_document(session_id=session_id, role=role, doc=doc, backend="codex")
            if (
                _AUDIT_ARGV_FLAGS[0] in argv
                and metrics["terminal_event"] not in _TERMINAL_EVENTS
            ):
                # A retry (no --json) legitimately has no terminal event, so the
                # argv guard is what keeps this warning specific to a genuinely
                # malformed stream.
                _log.warning(
                    "codex review role %r (session %r) produced a malformed/"
                    "incomplete JSONL audit stream (terminal_event=%r)",
                    role,
                    session_id,
                    metrics["terminal_event"],
                )
            return doc, None, metrics, rejected

    category = _classify_codex_failure(result)
    reason = _CATEGORY_TO_REASON[category]
    detail = ""
    if category == "nonzero_exit":
        # #1836, #2864: override the coarse reason only. *category* stays
        # "nonzero_exit" so the shared ExecutorFailureCategory taxonomy (and
        # the diagnostics bundle keyed by it) is untouched.
        refined, detail = _refined_nonzero_reason(result)
        reason = refined or reason
    # #2029: only a schema mismatch had a readable payload to lose findings
    # from. A timeout or spawn error produced no output document at all, so
    # "nothing to tally" and "tallied nothing" stay distinguishable.
    discarded_count, discarded_severities = (
        _best_effort_discarded_tally(result.output_file_content)
        if category == "schema_mismatch"
        else (0, {})
    )
    _log.warning("codex review role %r failed: %s (%s)", role, reason, category)
    _persist_codex_role_diagnostics(
        session_id=session_id,
        role=role,
        category=category,
        result=result,
        argv=argv,
        duration_seconds=duration,
        schema_path=schema_path,
        output_path=output_path,
    )
    return (
        None,
        ReviewerRunFailure(
            role=role,
            reason=reason,
            discarded_finding_count=discarded_count,
            discarded_finding_severities=discarded_severities,
            detail=detail,
        ),
        metrics,
        [],
    )


class _RoleBudget(NamedTuple):
    exhausted: bool
    timeout_seconds: int | None


def _role_deadline(wall_clock_budget_seconds: int | None) -> float | None:
    """The shared monotonic deadline for one roles run (``None``: no budget)."""
    if wall_clock_budget_seconds is None:
        return None
    return time.monotonic() + wall_clock_budget_seconds


def _role_budget(deadline: float | None) -> _RoleBudget:
    """The per-role timeout under *deadline* (``None``: no deadline at all).

    Shared by ``run_codex_roles`` and ``run_claude_roles``: a role that cannot
    get at least ``_MIN_ROLE_TIMEOUT_SECONDS`` is exhausted.
    """
    if deadline is None:
        return _RoleBudget(exhausted=False, timeout_seconds=None)
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_ROLE_TIMEOUT_SECONDS:
        return _RoleBudget(exhausted=True, timeout_seconds=None)
    return _RoleBudget(
        exhausted=False,
        timeout_seconds=max(int(remaining), _MIN_ROLE_TIMEOUT_SECONDS),
    )


def run_codex_roles(
    *,
    runner: CodexRunner,
    worktree: Path,
    roles: list[str],
    prompts_by_role: dict[str, str],
    model: str | None,
    reasoning_effort: str | None,
    wall_clock_budget_seconds: int | None,
    session_id: str,
    output_schema: dict[str, Any] | None = None,
    parser: _DocumentParser | None = None,
    persist: _DocumentPersister | None = None,
    owner: TurnOwner,
) -> tuple[
    list[ReviewerFindingsDocument],
    list[ReviewerRunFailure],
    dict[str, ReviewerRunMetrics],
    list[RejectedFinding],
]:
    """Run every role under one shared wall-clock deadline (Comment 3).

    A ``None`` budget means no deadline (unlimited per-role timeout). Otherwise a
    single deadline is computed once; each role gets the remaining budget (never
    below ``_MIN_ROLE_TIMEOUT_SECONDS``), and a role that cannot get at least the
    floor is skipped as ``budget_exhausted`` — mandatory roles that already ran
    are unaffected.

    The per-run scratch dir (schema/output files, see ``_codex_scratch_dir``)
    is removed before returning, success or failure — it lives under the
    shared, long-running ``state_dir()``, not an auto-cleaning
    ``tempfile.TemporaryDirectory()``, so leaving it behind on every call
    leaks disk on a long-running dispatch host (MUST_FIX 1, #1236).

    The third return element maps each role that actually invoked codex to its
    audit telemetry (#1710). A ``budget_exhausted`` skip never calls
    :func:`_run_codex_role`, so it correctly contributes no entry — "no
    telemetry" and "telemetry showing nothing happened" are different facts.

    The fourth (#2029) concatenates every role's parse-time schema rejects in
    role order, for ``consolidate_verdict``'s ``pre_validation_rejected``. A
    role that failed outright contributes nothing to it — its losses are
    recorded on its own :class:`ReviewerRunFailure` tally instead.

    *output_schema*, *parser* and *persist* (#4246) are forwarded to
    :func:`_run_codex_role` and apply to every role in the call; the codex
    Plan Reviewer station runs one role per call for that reason.

    *owner* (#4249) guards every role's turn. After the first
    ``read_only_role_wrote`` failure no further role starts (R3).
    """
    scratch_dir = _codex_scratch_dir(uuid.uuid4().hex)
    try:
        documents: list[ReviewerFindingsDocument] = []
        failures: list[ReviewerRunFailure] = []
        metrics_by_role: dict[str, ReviewerRunMetrics] = {}
        pre_validation_rejected: list[RejectedFinding] = []
        deadline = _role_deadline(wall_clock_budget_seconds)
        for role in roles:
            budget = _role_budget(deadline)
            if budget.exhausted:
                _log.warning("codex review role %r skipped: budget exhausted", role)
                failures.append(
                    ReviewerRunFailure(role=role, reason=CODEX_BUDGET_EXHAUSTED)
                )
                continue
            doc, failure, metrics, rejected = _run_codex_role(
                runner=relabeled(runner, role=role),
                worktree=worktree,
                role=role,
                prompt=prompts_by_role[role],
                model=model,
                reasoning_effort=reasoning_effort,
                timeout_seconds=budget.timeout_seconds,
                scratch_dir=scratch_dir,
                session_id=session_id,
                output_schema=output_schema,
                parser=parser,
                persist=persist,
                owner=owner,
            )
            metrics_by_role[role] = metrics
            pre_validation_rejected.extend(rejected)
            if doc is not None:
                documents.append(doc)
            if failure is not None:
                failures.append(failure)
                if failure.reason == READ_ONLY_ROLE_WROTE:
                    break
        return documents, failures, metrics_by_role, pre_validation_rejected
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
