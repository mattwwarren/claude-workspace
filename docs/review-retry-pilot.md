# One native reviewer retry

Run `uv run python scripts/measure_review_retry.py` from the checkout.
This offline simulation measures the coordinator and one fresh reviewer from
a recorded malformed return through the replacement response. The script
uses the repository's Stage 3 instructions and Performance Reviewer spec.
The ticket, tool list, history and seeded diff are synthetic.

| Coordinator input | Known UTF-8 bytes | Follow-up bytes included | Role launches | Seeded blockers retained |
| --- | ---: | ---: | ---: | ---: |
| Cold, full stage | 222,520 | 0 | 1 | 1/1 |
| Cold, recovery brief | 105,098 | 35,510 | 1 | 1/1 |
| Cold, additional routing rules | 109,799 | 40,211 | 1 | 1/1 |
| Warm, reuse loaded stage | 244,948 | 0 | 1 | 1/1 |
| Warm, reuse plus recovery brief | 246,773 | 0 | 1 | 1/1 |

The cold brief saves 117,422 known bytes in this fixture. With the stage
already in history, adding the brief costs 1,825 bytes. The warm control
therefore reuses the stage without fetching it again. Both controls send
the same required inputs to the reviewer. The simulated reviewer looks for
the seeded expression and returns a document through the normal parser.
Every document passed. This checks evidence transport and schema validity.
It provides no estimate of model recall or cost savings.

## What stays loaded

- Workspace code checks the pinned inputs, roster and eligibility before
  granting a one-role retry. The brief applies only to that recovery action.
- Repository instructions, the original agent specification, ticket
  decisions, applicable project extensions, diff, constraints and output
  contract remain mandatory. The coordinator retrieves the prerequisite and
  dispatch sections by their contract tags when absent.
- Large diffs and special routing require the workspace bookkeeping section.
  Missing inputs or ambiguous scope require the full stage guidance. A failed
  or degraded return still blocks advancement. Adjudication and independent
  confirmation remain outside this measurement window.
- The [inventory](stage-doc-rule-inventory-2026-12.md) classifies most text
  as guidance. This pilot leaves the stage files unchanged.

## Interpreting telemetry

No real harness ran in this comparison. Hidden setup, injected context,
cache activity, turns and token costs are unavailable. A real measurement
requires isolated parent usage snapshots. `measure_retry` uses each parent
once and includes its subagent model totals. It keeps observed token counts
separate from the existing Claude input-equivalent estimate. No queue or
stage totals are added. Missing component sizes and missing usage are null.
The recorded token totals cannot distinguish a missing individual cache
field from zero after a provider has aggregated it.

`cw review history --json` explains ledger reads with `read_mode` and
`read_cause`. `summary.reads_by_cause` counts full rounds and roster roles
seen in earlier rounds. An unrecorded historical basis and a changed base
both retain the full fallback. `summary.reviewer_protocol_retries` counts
explicit re-prompt entries on the selected session sentinel separately
from completed ledger rounds. For an active retry, use the workspace marker
count until the sentinel is available. These two views may overlap.
