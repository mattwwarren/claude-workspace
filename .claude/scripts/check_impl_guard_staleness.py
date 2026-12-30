#!/usr/bin/env python3
# cw-script-version: 3
"""Gate script: is the impl stage's `impl-complete` trailer still valid? (#1794)

Usage (from `/auto-dev-impl`'s Pre-Stage Detector Guard):
    python .claude/scripts/check_impl_guard_staleness.py \\
        --head-commit-at "$(git log -1 --format=%cI HEAD)" \\
        --regressed-into-stage "$REGRESSED_INTO_STAGE"

Context: the Pre-Stage Detector Guard used to treat an `Auto-Dev-Stage:
impl-complete` trailer on branch HEAD as unconditionally authoritative for
"nothing to do here." A deliberate regress into IMPL (`cw dev-queue requeue <T>
--regress --stage impl`, or the FINALIZE self-heal) mutates only queue state and
never touches git, so HEAD's trailer would silently override that backward move.

The regress marker is the only thing that makes the trailer stale (#4654). A
ticket comment newer than HEAD does not: comment text reaches the IMPL prompt as
context, and the dev-queue row, not a comment, sends work back.

Stdlib-only by design: nothing in `.claude/scripts/` depends on the `cw`
package, and this gate must keep working as a standalone script. Sibling of
`check_plan_scope_conformance.py` (#1779) in shape, exit convention, and
JSON-verdict-to-stdout contract.

Exit codes:
    0  — verdict computed (whether or not it is stale).
    2  — usage / parse error: unparseable `--head-commit-at`, or an argument this
         version does not take. Does NOT block: the caller's prose treats exit 2
         as "cannot determine staleness — fail open to the existing
         short-circuit behaviour", the same fail-open convention as
         `check_not_main_checkout.py`'s and `check_plan_scope_conformance.py`'s
         exit 2.

The JSON verdict is written to stdout on exit 0:
    {"stale": bool, "reasons": [...], "head_commit_at": "<iso>",
     "regressed_into_stage": "<stage>|\"\""}

`reasons` is the operator-facing audit surface: the guard copies it into
`friction_highlights` so a run that declined to short-circuit says why.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

_REASON_REGRESSED = "regressed_to_impl"


def _parse_iso8601(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, or return None if it is unparseable.

    A naive result is pinned to UTC so it can never raise TypeError when
    compared against an offset-aware one. Python 3.11+ `fromisoformat` already
    accepts a `Z` suffix; the explicit normalisation is defence in depth for
    anyone running this standalone script under an older interpreter, which is
    a real possibility precisely because it takes no dependency on `cw`.
    """
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.endswith(("Z", "z")):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def compute_verdict(
    head_commit_at_raw: str, regressed_into_stage: str
) -> dict[str, object]:
    """Build the regress verdict.

    ``regressed_into_stage`` is judged by *presence*, not by value: it is
    already a per-arrival marker (dispatch clears it the moment this stage's
    session is spawned), and only ``auto-dev-impl.md`` reads it, so a non-empty
    value can only ever mean "this impl entry was reached via a backward move."
    Thresholding it — the way the cumulative ``regress_attempts`` counter would
    have to be — is exactly the false positive this field exists to avoid.
    """
    reasons = [_REASON_REGRESSED] if regressed_into_stage.strip() else []
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "head_commit_at": head_commit_at_raw,
        "regressed_into_stage": regressed_into_stage,
    }


def main(argv: list[str] | None = None) -> int:
    """Run the gate. Return 0 (verdict computed) or 2 (usage/parse error)."""
    parser = argparse.ArgumentParser(
        description=(
            "Decide whether an `Auto-Dev-Stage: impl-complete` trailer is still"
            " authoritative, or has been invalidated by a deliberate regress."
        ),
    )
    parser.add_argument(
        "--head-commit-at",
        required=True,
        help="Branch HEAD's committer date, ISO-8601 (git log -1 --format=%%cI)",
    )
    parser.add_argument(
        "--regressed-into-stage",
        default="",
        help=(
            "Raw queue_metadata.regressed_into_stage from .claude/cw-context.json;"
            " empty (jq's `// empty` on null) means no regress"
        ),
    )
    args = parser.parse_args(argv)

    if _parse_iso8601(args.head_commit_at) is None:
        print(
            "check_impl_guard_staleness: could not parse --head-commit-at"
            f" {args.head_commit_at!r} as an ISO-8601 timestamp — cannot"
            " determine staleness.",
            file=sys.stderr,
        )
        return 2

    verdict = compute_verdict(args.head_commit_at, args.regressed_into_stage)
    print(json.dumps(verdict, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
