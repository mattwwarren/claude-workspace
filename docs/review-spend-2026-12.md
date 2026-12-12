# RFC 0022 review spend after delta review

The first post-rollout sample does **not** establish savings. Review's share
of measured cost rose 3.7 percentage points. Review sessions per ticket
fell from 2.8 to 2.0, but only three recorded loop rounds used a delta.
Eight repeat rounds went back to a full review when the base changed.

## Results

The before window reproduces [M3 section 3](start-context-baseline-2026-12.md#3-report-produced-baseline-from-2026-12-07t0700z).
The after window starts at the first whole minute after both review changes
landed (R2 in #4188 and R3 in #4189). Both windows use UTC and exclude the
end instant. Measurement was taken on December 11, 2026, US Eastern time.

| Metric | Dec 7 07:00 to Dec 8 16:00 | Dec 9 08:09 to Dec 11 08:09 |
| --- | ---: | ---: |
| All sessions with cost ratios / all sessions | 125 / 180 | 56 / 60 |
| Review sessions with cost ratios / all review sessions | 53 / 82 | 21 / 22 |
| Review input-token equivalents | 177,730,602 | 73,463,058 |
| All-stage input-token equivalents | 303,266,928 | 117,983,023 |
| Review share of measured cost | 58.6% | 62.3% |
| Review subagent share of review cost | 63.1% | 45.6% |
| Subagent transcripts per costed review session | 5.2 | 5.9 |
| Review sessions per ticket | 2.8 | 2.0 |
| Tickets with review sessions | 29 | 11 |
| Full confirmations with new accepted findings | 10 / 13 (76.9%) | 0 / 3 (0%) |

The first nine rows come from `cw usage-report` at d6a84370c. The report
weights Claude input, cache writes, cache reads and output at 1, 2, 0.1
and 5 respectively, including subagent work. It leaves sessions with
missing usage or missing ratios unpriced. The earlier RFC motivation's
42% estimate used a different reader and window. Use 58.6% for this
comparison. Neither the totals nor the percentages estimate subscription
quota consumed.

```sh
cw usage-report --since 2026-12-07T07:00:00Z --until 2026-12-08T16:00:00Z
cw usage-report --since 2026-12-09T08:09:00Z --until 2026-12-11T08:09:00Z
```

The windows differ in length, stage mix and coverage. For example, the
second has 26 finalize sessions and five implementation sessions, compared
with nine and 41 before. One ticket can straddle the boundary. A lower
total over fewer tickets gives no estimate of the savings on equivalent
work. This comparison predates live verification of P3 (#4106).

## What the ledgers show

The usage report has no round outcomes. For the last row and the breakdown
below, count rounds by `recorded_at` in retained worktree convergence
ledgers, separately from sessions selected by start time. These are
observations of available records. Removed worktrees, unrecorded rounds
and failed reviewer attempts can be absent.

| Loop basis | Before | After |
| --- | ---: | ---: |
| No recorded basis | 45 | 0 |
| Full first read (`first_round`) | 0 | 2 |
| Full fallback (`base_changed`) | 0 | 8 |
| Full fallback (`backend_changed`) | 0 | 1 |
| Delta | 0 | 3 |

Nine of twelve repeat reads fell back to full. Before rollout the basis
was absent, so historical fallback reasons are unknown. All 14 later loop
records were Claude-native. The three delta rounds recorded rosters of
6, 7 and 6 roles (#3976 round 2 and #4107 rounds 2 and 4). The preceding
rosters had 8, 6 and 7 roles. A narrower diff can still engage most of the
reviewers. Inspect the base changes first when investigating repeat reads.

**Did confirmation catch a blocker missed by a narrower roster?** No such
case was observed. None of the three later confirmations (#4030, #4051
and #4052) followed a recorded delta loop on its ticket. They cannot test
that risk. The ten earlier confirmations with findings were all Codex
reviews. The three later confirmations were all Claude reviews. A finding
here means a new accepted finding of any severity. Changes in the rate
cannot be attributed to delta review. A follow-up sample should pair each
delta with its subsequent full confirmation in the same epoch and inspect
any new blockers against the omitted roles.

## Reproducing the round counts

Run locally against the retained queue worktrees. The snippet prints
aggregate counts only. It excludes `kind=delta` resolution confirmations
(one before, none after) from both the loop and full-confirmation counts.

```python
from collections import Counter
from datetime import datetime
from pathlib import Path
import json

windows = [
    ("2026-12-07T07:00Z", "2026-12-08T16:00Z"),
    ("2026-12-09T08:09Z", "2026-12-11T08:09Z"),
]
for start, end in windows:
    counts = Counter()
    for path in (Path.home() / ".cw/wt").glob("*/*/.cw/review-convergence.json"):
        for row in json.loads(path.read_text())["rounds"]:
            when = datetime.fromisoformat(row["recorded_at"])
            if not datetime.fromisoformat(start) <= when < datetime.fromisoformat(end):
                continue
            if row["kind"] == "loop":
                basis = row.get("basis") or {}
                counts[basis.get("full_reason") or basis.get("mode", "unknown")] += 1
            elif row["kind"] == "confirm":
                counts["confirm"] += 1
                counts["with findings"] += int(row["new_accepted"] > 0)
    print(start, counts)
```
