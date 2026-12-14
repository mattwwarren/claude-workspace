"""Codex fix-loop adapter for CodexExecutor's REVIEW stage (#1392).

Wraps :func:`cw.codex_review.run_review` in a bounded fix loop: after an
initial (cycle 0) review pass that surfaces blocking MUST_FIX findings, cw runs
up to ``_MAX_FIX_CYCLES`` cycles of ``codex exec`` fix invocations (in the
sandbox the developer's codex configuration selects, #4253), committing each
cycle's real changes and re-running the per-role review pass over the delta to
see which findings cleared.
``CodexExecutor.spawn()``'s Step 3 delegates to :func:`run_review_with_fix_loop`
instead of ``run_review``.

This package was split out of a single ``codex_fix_loop.py`` module plus its
three flat ``codex_fix_loop_*`` siblings (#2370); the import surface
(``from cw.codex_fix_loop import X``) is preserved here via re-exports.
Internal cross-references use the direct submodule path, never this package.
A test that patches a name one of these submodules imported from elsewhere
must target the submodule that looks it up at call time
(``cw.codex_fix_loop.review_pass.run_review``), not this package. Submodules:

- ``_driver`` — :func:`run_review_with_fix_loop`, the wall-clock budget
  helpers, and the per-cycle exit decision.
- ``review_pass`` — one review pass: cycle 0's ``run_review`` and the per-cycle
  delta re-review, with the prompt-size park (#2867, #2877, #2888).
- ``commit`` — one cycle's fix invocation, out-of-scope sensitive-path check,
  and commit (argv/prompt builders included).
- ``stage_verification.baseline`` — the per-cycle clean-start baseline and the
  measurement of
  what a cycle itself changed (#2633).
- ``cycle_restore`` — pins a refused cycle's edits under
  ``refs/cw/refused-cycles/`` and resets the worktree to HEAD, so the worktree
  reads clean for a requeue (#2967).
- ``provenance`` — the versioned record a preserved refusal's ref carries in
  its commit message, and the reader that classifies a ref as valid, legacy or
  malformed (RFC 0024 D-I3, #4248).
- ``restore_report`` — the ``CycleRestore`` outcome record and its park text,
  re-exported by ``cycle_restore`` (#3268).
- ``stage_verification.fence`` — the fix-cycle scope fence (#2485) and revert guard
  (#2492),
  checked on the cycle's measured changes before it is committed.
- ``stage_verification.growth`` — the in-file growth budget and its lock, state-file and
  path-constant detectors (#2633), plus :class:`RunGrowth`, the cumulative
  budget's anchor shared across one clean-mode run's loop calls (#2816).
- ``constraints`` — the operator's binding constraints from the resolutions
  comment AND the row's ``cw review constrain`` entries (#2964), merged
  additively: prompt section and forbidden-token check (#2633).
- ``hook_failure`` — a rejected commit hook parked as ``codex_fix_hook_failed``
  with capped, redacted output (#2633), after at most one repair turn for a
  content-only rejection (#2987).
- ``gates`` — the repo's quality gates, pinned at cycle start and run before
  each fix commit; a failure parks ``codex_fix_gate_failed`` (#3056). Never
  kills a gate: a slow one only emits ``codex_fix.gate_slow``.
- ``gate_autofix`` — the helpers behind a declared gate autofix (#3412): the
  exception-safe ``quality_gates.autofix`` config reader, the
  ``quality_gates.accept_hook_rewrite`` opt-out reader (#3689), the ignored-file
  snapshot taken before an autofix, the tree diff, and ``revert_to_tree``, the
  path-targeted revert with a ``read-tree`` fallback the gate runner uses to
  undo a rejected autofix (#3420, #3423).
- ``duplicate_reader`` — the duplicate-reader signal (#2667): parks a cycle
  that adds a reader, parser or snapshot helper while an open finding says it
  duplicates an existing function. Hooked from ``commit._growth_breach``.
- ``stage_verification.posted_text`` — the one redact-and-cap helper for text a guard
  posts.
- ``park`` — the terminal park/clean-exit builders and the terminal
  ``Review`` reconstruction.
- ``snapshot`` — per-cycle ``ReviewVerdict`` snapshot persist/finalize and the
  ``friction_highlights`` pointer (#1763).
- ``convergence`` — the delta-aware admission gate and cross-cycle
  open-finding tracker (#1837).
- ``coverage`` — ``DeltaGap``, the carried coverage gap of the sharded
  re-reviews, which the clean exit refuses over (#2877).
- ``divergence`` — the loop-wide divergence guard (#2394). Progress is net:
  resolved originals minus new findings attributed to the loop's own code
  (#2665).
- ``loop_citation`` — loop-added symbol extraction and the finding-text match
  behind that attribution (#2665); pure, no git.
- ``stage_verification.push`` — push-and-verify for fix-cycle commits (#2354).
- ``seed`` — merges a dirty Claude confirm round's MUST_FIX findings into the
  cycle-0 verdict (#2807).
- ``rounds`` — the per-cycle observer seam (``CycleRound``, ``RoundStop``,
  ``CycleObserver``) a clean-mode ledger recorder plugs into (#2816).
"""

from __future__ import annotations

from cw.codex_fix_loop._driver import (
    _MAX_FIX_CYCLES,
    run_review_with_fix_loop,
)
from cw.codex_fix_loop.commit import (
    _build_fix_codex_argv,
    _build_fix_prompt,
    _commit_fix_cycle,
)
from cw.codex_fix_loop.rounds import CycleObserver, CycleRound, RoundStop
from cw.codex_review._const import FIX_CYCLE_FLOOR_SECONDS
from cw.stage_verification.growth import RunGrowth

__all__ = [
    "FIX_CYCLE_FLOOR_SECONDS",
    "_MAX_FIX_CYCLES",
    "CycleObserver",
    "CycleRound",
    "RoundStop",
    "RunGrowth",
    "_build_fix_codex_argv",
    "_build_fix_prompt",
    "_commit_fix_cycle",
    "run_review_with_fix_loop",
]
