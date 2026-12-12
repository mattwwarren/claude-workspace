"""Offline RFC 0023 retry comparison.

Run with uv run python scripts/measure_review_retry.py.

This is a synthetic coordinator and a deterministic reviewer, with no harness
or external calls. The measured window ends when the retry frame returns.
Both paths count the reviewer payload separately from the coordinator reads.
"""

from __future__ import annotations

import json
from pathlib import Path

from cw.review_findings import parse_reviewer_document
from cw.review_retry import measure_retry, retry_brief

_ROOT = Path(__file__).resolve().parents[1]
_ROLE = "Performance Reviewer"
_SEED = "    for item in items: fetch_one(item)"
_DIFF = f"diff --git a/jobs.py b/jobs.py\n@@ -1,1 +1,2 @@\n def run(items):\n+{_SEED}\n"
_TICKET = "Batch all items into one request. No per-item fetches."
_TOOL_LIST = "Read, Grep, Glob, Bash, Agent"


def _review(payload: str) -> dict[str, object]:
    """A seeded parser check, never evidence of a model finding the blocker."""
    findings = []
    if _SEED in payload:
        findings.append(
            {
                "file": "jobs.py",
                "line_start": 2,
                "line_end": 2,
                "severity": "MUST_FIX",
                "summary": "Per-item request inside loop",
                "consequence": "One request per item violates the batch requirement",
                "suggested_fix": "Batch the fetch",
                "confidence": "HIGH",
                "evidence": _SEED,
            }
        )
    return {
        "reviewer_role": _ROLE,
        "status": "ok",
        "detail": "Checked batch request count",
        "findings": findings,
    }


def _section(stage: str, start: str, stop: str) -> str:
    left = stage.index(f"<!-- el: review.{start} -->")
    right = stage.index(f"<!-- el: review.{stop} -->", left)
    return stage[left:right]


def compare(*, warm: bool, compact: bool, exception: bool = False) -> dict[str, object]:
    stage = (_ROOT / ".claude/commands/auto-dev-review.md").read_text()
    role = (_ROOT / ".claude/agents/performance-reviewer.md").read_text()
    setup = (_ROOT / "CLAUDE.md").read_text()
    dispatch = _section(stage, "persist-and-reconcile-each-reviewer", "engine-round")
    prereqs = _section(stage, "no-plan", "spawn-review-agents")
    rubric = dispatch[
        dispatch.index("**Every reviewer prompt must include:") : dispatch.index(
            "<!-- el: review.unparseable-response-vs-truncated-response -->"
        )
    ]
    original = role + rubric + _TICKET + _DIFF
    brief = retry_brief(
        role=_ROLE,
        head="a" * 40,
        basis="b" * 40,
        completed_roles=("A", "B", "C", "D", "E"),
    )
    # The warm coordinator has the original instructions in its history.
    # Neither path charges a second fetch when the context is still present.
    history = stage + original + "<<<REVIEW_FINDINGS {" if warm else ""
    followup = ""
    if compact and not warm:
        followup = prereqs + dispatch
        if exception:
            followup += _section(
                stage,
                "round-workspace-bookkeeping",
                "persist-and-reconcile-each-reviewer",
            )
    document, rejected = parse_reviewer_document(_review(original))
    valid = document.status == "ok" and not rejected and document.reviewer_role == _ROLE
    components = {
        "setup": setup,
        "tool_listing": _TOOL_LIST,
        "harness_injected": None,
        "resumed_history": history,
        "stage": "" if compact or warm else stage,
        "brief": brief if compact else "",
        "lookups": followup,
        "reviewer_role": role,
        "reviewer_constraints_and_schema": rubric,
        "ticket_and_diff": _TICKET + _DIFF,
    }
    return {
        **measure_retry(components=components, sessions=[], launches=1, valid=valid),
        "seeded_blockers_retained": sum(
            f.severity == "MUST_FIX" for f in document.findings
        ),
    }


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "simulation": True,
                "cold_full": compare(warm=False, compact=False),
                "cold_brief": compare(warm=False, compact=True),
                "cold_exception": compare(warm=False, compact=True, exception=True),
                "warm_reuse": compare(warm=True, compact=False),
                "warm_brief": compare(warm=True, compact=True),
            },
            indent=2,
        )
    )
