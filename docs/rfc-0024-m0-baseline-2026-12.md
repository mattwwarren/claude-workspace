# Sprint flow baseline, 2026-12 (RFC 0024 M0)

RFC 0024 (stage-local recovery) asks for a frozen baseline of the sprint that
motivated it, so that M1 can measure the same figures after the P and I
tickets land. This document is that baseline. Its data is
[`rfc-0024-m0-baseline-2026-12.json`](rfc-0024-m0-baseline-2026-12.json), the
`flow` object of `cw usage-report --flow --json`, committed unchanged.

Every figure below comes from that one command run over a frozen copy of the
recorded data. Nothing was edited by hand.

## Privacy

The baseline holds counts, token totals and registered reason or status names
only. Tickets are labelled `T01` to `T10` in first-dispatch order. No client,
repository, ticket id, session id, path, actor, message text or finding text
appears in either file. The labels hide names, not activity: someone who knows
the order the sprint's tickets were dispatched in can match a row to its
ticket.

The raw inputs are kept privately, outside the repository. Only the digest of
their manifest is recorded here, so the baseline can be reproduced only by
whoever holds those inputs.

## Window and inputs

- Window: `[2026-12-12T14:14:30Z, 2026-12-13T11:44:23Z)`, end exclusive.
- Clients: the two sprint clients, given at run time as `<client>`.
- Inputs, frozen on 2026-12-13 into a private, mode 0700 directory
  (`<snapshot-dir>` below): the cw state (`sessions.json`, `dev_queue.json`,
  the per-session diagnostics bundles), the event inbox and its two dated
  archives that cover the window, and the orchestrator's codex rollout.
- `sha256` of the snapshot's `MANIFEST.sha256` (one digest per snapshot file):
  `70fe2c2bdb45d9acff111c02d830a7ebd5ee52efa3a3c27baa91f86cecd26902`.
  `sha256sum -c MANIFEST.sha256` passed, with no failures, before the run.

Recorded data expires: per-session diagnostics are swept after
`diagnostics_retention_hours` (default 24) and dated event archives after
`event_archive_retention_days` (default 30). The report reads only the hot
`sessions.json`, not archived session files. The codex rollout belongs to
codex; its retention is not known. The
snapshot exists so the run can be repeated after those sweeps.

## Command

```bash
uv run env XDG_DATA_HOME=<state-copy> cw usage-report --flow --json \
  --since 2026-12-12T14:14:30Z --until 2026-12-13T11:44:23Z \
  --client <client> --client <client> \
  --orchestrator-rollout <snapshot-dir>/rollout/<rollout-file>.jsonl
```

`<state-copy>` is a writable directory that holds a copy of the snapshot's `cw/`
directory (so `<state-copy>/cw/sessions.json` exists). It must be writable
because reading the inbox takes its lock, which creates a lock file; the frozen
copy was left untouched. The `env` sits inside `uv run` so uv does not pick up the
overridden data directory. The committed `.json` is the `flow` key of the
output.

## Definitions

- **Dispatch** (recorded): a session of a selected client whose name carries a
  ticket id (`<client>/auto-dev/<ticket>`) and whose `started_at` falls in the
  window. Each one is cross-checked against a `session.spawned` event.
- **In flight**: a dispatch with no `completed_at`, or one at or after the
  window end. It counts as a dispatch and adds no usage or outcome.
- **Usage set**: sessions whose `completed_at` (else `started_at`) falls in the
  window, minus those with no `completed_at`. Usage, plan outcomes and the
  sentinel half of accepted plans come from it.
- **Station call** (recorded): one recorded Plan Reviewer or Plan Soundness
  turn, `usage.by_stage.plan_station.turns`. A failed turn that recorded no
  usage is not counted.
- **Review-role call** (recorded): one recorded code-review role turn,
  `usage.by_stage.review_role.turns`. A separate column, not a station call.
- **Plan revision** (proxy): over plan sessions, the sum of
  `max(plan turns - 1, 0)`: every plan turn after the scan. A run with no scan
  turn undercounts.
- **Automated requeue** (proxy): every `ticket.requeued` event, broken down by
  `reason`. All 79 carry `cli_requeue`, and the record cannot say whether an
  agent or a person typed the command.
- **Recorded resolution** (proxy for replies): distinct
  `ticket.resolution_recorded` digests per ticket. Orchestrator-authored and
  human-authored entries look the same.
- **Operator constraint** (recorded): distinct digests of
  `ticket.constraint_recorded` with kind `operator`. The plan stage's own
  `adopted_assumption`, `non_goal` and `plan_decision` entries are counted
  apart.
- **Unique human reply** (recorded, fleet only): `UserMessage` items in the
  orchestrator's rollout, inside the window, deduplicated by item id: answers
  to `request_user_input_async` plus untagged typed messages, with the first
  typed message (the kickoff) excluded. Per ticket it is unknown.
- **Accepted plan** (recorded): a plan session whose sentinel status is
  `stage_complete`, or a `task.stage_changed` advance out of `plan`; one per
  ticket.
- **Uncached input**: `input_tokens - cached_input_tokens`, the formula the
  report's pricing uses. Output and cached reads are the recorded fields.
- **Per accepted plan**: pooled spend over every selected session divided by
  the accepted-plan count, as planning (`plan` plus `plan_station`) and all
  stages. Tickets that never got a plan accepted stay in the numerator.
  Orchestrator tokens are not included.

Event figures are reported only when the event history reaches back to the
window start and every dispatch has its `session.spawned` event. Both held for
this window (`events_covered: true`, no spawned session without a record).

## Fleet totals

- tickets: 10
- dispatches: 107
- in_flight: 2
- completed_sessions: 105
- station_calls: 124
- review_role_calls: 315
- plan_revisions_proxy: 104
- automated_requeues_proxy: 79
- recorded_resolutions_proxy: 44
- operator_constraints: 12
- plan_stage_constraints: 26
- regressions: 0
- terminal_must_fix: 89
- accepted_plans: 8
- unique_human_replies: 9

Every usage-set session recorded complete codex usage (`incomplete_sessions`
and `unsplit_sessions` are 0), so no figure is a lower bound. Review-role calls
are 322 if the two in-flight sessions are counted; the baseline leaves them
out, as it does all their usage.

Orchestrator (fleet only): 6 question replies, 3 unprompted typed follow-ups,
1 kickoff excluded, 6 questions asked. Its window spend was 692,551 uncached
input, 117,996 output and 133,380,224 cached tokens.

## Report output

The text form of the same run, flow section only, verbatim:

```text
Flow (one row per ticket, T01, T02, ... in first-dispatch order; unknown is never zero, >= marks a lower bound):
  events covered: yes; spawned sessions with no record: 0
  ticket  dispatches  in flight  completed  station calls  review calls  revisions (proxy)  requeues (proxy)  resolutions (proxy)  operator constraints  plan constraints  regressions  accepted plan
  T01             15          0         15             10           216                  6                11                    1                     7                 5            0            yes
  T02             16          0         16             17             8                 14                12                    5                     1                 3            0            yes
  T03              6          0          6              3             8                  1                 2                    0                     0                 2            0            yes
  T04             11          0         11             12       unknown                 11                 9                    3                     0                 3            0            yes
  T05              6          0          6              4             4                  2                 2                    1                     0                 3            0            yes
  T06             10          0         10             20       unknown                 18                 9                    9                     0                 0            0             no
  T07             10          0         10             11            44                  9                 6                    4                     1                 4            0            yes
  T08             11          0         11             20       unknown                 19                11                   10                     0                 0            0             no
  T09             11          1         10              6            35                  5                 8                    2                     3                 3            0            yes
  T10             11          1         10             21       unknown                 19                 9                    9                     0                 3            0            yes
  total          107          2        105            124           315                104                79                   44                    12                26            0              8

Tokens per ticket:
  ticket        uncached input     output  cached reads
  T01               18,950,900  1,682,405   179,086,848
  T02                4,068,043    594,195    47,351,296
  T03                1,393,116    103,503    14,116,480
  T04                2,782,079    452,706    33,989,376
  T05                1,138,792    110,792    17,072,768
  T06                3,304,007    629,162    20,194,304
  T07                5,816,291    604,151    61,085,696
  T08                3,346,825    577,557    19,682,688
  T09                5,135,406    508,664    76,771,072
  T10                5,101,817    797,568    42,584,704
  unattributed         unknown    unknown       unknown
  total             51,037,276  6,060,703   511,935,232

Tokens by usage stage (fleet):
  stage             uncached input     output  cached reads
  plan                  10,543,036  2,630,991    57,703,808
  plan_station          11,625,731    841,274    92,442,496
  impl                   2,184,524    422,247    65,728,512
  finalize                 379,497     11,612     1,389,824
  review_role           23,469,373  1,719,085   179,871,488
  engine_aggregate         unknown    unknown       unknown
  fix                    2,835,115    435,494   114,799,104
  tracker_io               unknown    unknown       unknown
  session                  unknown    unknown       unknown

plan outcomes (plan sessions): codex_error: 2, codex_plan_gate_failed: 3, plan_missing_context: 1, plan_unreviewable: 47, plan_unsound: 3, stage_complete: 8
terminal MUST_FIX: 89 (blocks with no parsable line: 0)
requeue reasons (proxy): cli_requeue: 79
accepted plans: 8
Per accepted plan (pooled spend over accepted plans):
  planning: uncached 2,771,096, output 434,033, cached 18,768,288
  all stages: uncached 6,379,660, output 757,588, cached 63,991,904
Orchestrator (codex rollout, fleet only):
  question replies: 6
  typed messages: 3 (kickoff excluded: 1)
  questions asked: 6
  unique human replies: 9
  tokens: uncached 692,551, output 117,996, cached 133,380,224
not recorded (unknown, never zero): plan_rounds, deadlock_parks, decision_parks, must_fix_by_rule_and_kind, would_be_downgrades, applied_downgrades, impl_repair_turns, impl_repair_outcomes, human_replies_per_ticket
```

`review calls` reads `unknown` for four tickets: none of their usage-set
sessions has a `review_role` entry, which is not the same as zero.

## Reconciliation with the RFC's figures

The RFC quotes figures taken from the same records. Recomputed by this
report:

- 107 worker sessions, 105 completed and 2 in flight: exact.
- 64 plan sessions, 47 / 3 / 3 / 2 / 1 / 8 by outcome: exact.
- Planning including stations, 22.17M uncached / 3.47M output: 22,168,767 /
  3,472,265, exact.
- Review 23.47M / 1.72M, fix 2.84M / 0.44M, impl 2.18M / 0.42M and finalize
  0.38M / 0.01M: exact (stage table above).
- 89 terminal Plan Reviewer MUST_FIX: exact.
- Orchestrator 0.69M / 0.13M: the uncached figure is exact (692,551, the
  window delta). **The output figure does not reconcile**: the window delta is
  117,996, and 139,441 is the cumulative figure at the window end, including
  turns before the window.

These match only when usage is placed by `completed_at` (else `started_at`), as
the rest of `cw usage-report` does, and dispatches by `started_at`.

Not attempted, because they need finding text or diffs, which M0 does not
read: the count of distinct review summaries and documents, the per-reviewer
split, and the RFC's per-ticket diff detail.

## Unknown, never zero

- **No historical record**, emitted as `null` under `not_recorded`: plan
  rounds, deadlock parks, decision parks, MUST_FIX by rule id and kind,
  would-be and applied downgrades, IMPL repair turns and their outcome, human
  replies per ticket. M1 fills these once the P and I tickets record them.
- **Unrecorded spend**: courier and tracker turns, the degrade-and-retry rerun
  and failed turns with no usage block are not in any token figure. The
  `tracker_io` and `engine_aggregate` stages read `null`, not 0.
- **Claude-lane sessions** record one `session` stage with no per-turn-kind
  split. None contributed here; in a window where one does, the call counts
  and per-stage figures become lower bounds (`unsplit_sessions`).

## For M1

Run the same command with M1's own window and compare against the committed
`.json`. The `flow` object carries its own `schema_version` (1), versioned
apart from the report's.
