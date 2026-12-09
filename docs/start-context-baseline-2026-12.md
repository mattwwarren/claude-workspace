# Start-context baseline, 2026-12 (RFC 0022 M3)

RFC 0022 asks for a 2026-12-06 baseline produced by `cw usage-report`, so that
R5 (#4116) can compare the narrowed worker context against it. No Claude usage
was recorded for the window that the 2026-12-06 measurement covered: Claude
session usage recording (M1, #4101) merged on 2026-12-07 at about 00:30 UTC,
and the earliest session with a recorded start context started a minute
later. The report has nothing to read for that window, and replaying old
transcripts is out of scope.

The criterion is therefore met in two parts:

- The RFC's own figures (section 1) stand as the 2026-12-06 baseline.
- Section 3 is the first baseline produced by the report itself, from
  2026-12-07T07:00:00+00:00, after the pipeline stage stamp (M2, #4102)
  merged.

**R5 (#4116) compares against section 3**, because it is like-for-like: same
reader, same formulas, same session selection. Section 1 is context only, for
the earlier window and for the difference in method.

Every block below is labelled by its source. The report output is pasted
verbatim. The report's only dollar figures are priced `By model` rows; no model
in either window had a configured price, so every row reads `no price` and no
line was dropped.

## 1. RFC 0022 Motivation figures (2026-12-06)

Source: one-off script over raw transcripts, not produced by `cw usage-report`.
Quoted from `docs/rfcs/0022-worker-context-cost.md`, Motivation:

> **The measurement (2026-12-06).** 101 worker sessions and 285 subagent
> transcripts from two client repos over two days, read from Claude transcript
> usage fields. Costs are input-token equivalents at each model's own price
> ratios (cache write 2x at the one-hour tier, cache read 0.1x, output 5x), so
> they are comparable within a model and are not dollars.
>
> - Every stage session starts at 109K to 136K tokens before its first action.
>   A session started without a stage command starts at about 73K.
> - Writing that context and re-reading it every turn is 52% of main-session
>   cost (70% for finalize). Output tokens are 15%.
> - A review session's start context, by size: the stage doc 157K characters,
>   the skill listing 67K, instruction files 59K, tool, agent and MCP listings
>   51K, the output style 10K.
> - Subagents are 48% of all spend. Review runs 6.4 subagents per session and
>   1.9 sessions per ticket; plan runs 3.4 subagents per session.
> - By stage, with subagents: review 42%, plan 30%, impl 17%, finalize 9%.

## 2. Report output for 2026-12-04 to 2026-12-07

Source: `cw usage-report` output, default text, no `--include-identifiers`.
The first line is the stderr archive notice.

```
$ uv run cw usage-report --since 2026-12-04T00:00:00+00:00 --until 2026-12-07T00:00:00+00:00
4 archived session files may hold in-window sessions; not read (see sessions.<date>.json)
usage report: 2026-12-04T00:00+00:00 to 2026-12-07T00:00+00:00 (UTC, end exclusive)
sessions in window: 233
  with recorded tokens: 49 (recorded 49, partial 0)
  no usage recorded: 184 sessions (unknown, not zero)

By model (sessions per row are distinct, not additive):
  model         sessions  input (incl. cached)       cached  cache write   output  reasoning        total  turns      cost
  gpt-6-luna          39           176,573,458  170,940,544            0  858,478    368,853  177,431,936     39  no price
  gpt-5.6-luna        10            57,736,319   51,939,072            0  422,731    315,317   58,159,050     58  no price

By stage (tokens only):
  stage        sessions  input (incl. cached)       cached  cache write   output  reasoning        total  turns
  impl               37           178,620,459  173,074,688            0  864,930    369,559  179,485,389     37
  finalize            3             1,239,375    1,005,440            0    8,463      5,296    1,247,838      3
  review_role         9            54,449,943   48,799,488            0  407,816    309,315   54,857,759     57

Pipeline stage cost (input-token equivalents, not dollars):
  Weights: uncached input 1x, cache write 2x, cache read 0.1x, output 5x. Every cache write is weighted at the one-hour 2x because the record does not split tiers.
  Only Claude transcript records are weighted. "no ratios" and "no usage" sessions are left out of cost and share figures, never counted as zero; n/a means nothing to compute from.
  Cost includes subagent spend. Carry = start context x (2 + 0.1 x (turns - 1)), estimated for 0 of 0 costed sessions; carry share is carry over their main-session cost.
  Carry share is an upper-leaning estimate that can exceed 100% for a short session that starts on a warm cache. It is not clamped.
  sessions/ticket counts every session with a ticket id, whatever its usage state; fix-agent and other unticketed sessions are left out.
  stage     sessions  costed  no ratios  no usage  cost  cost share  carry share  subagent share  subagents/session  tickets  sessions/ticket
  impl            48       0         37        11   n/a         n/a          n/a             n/a                n/a        8              6.0
  review          11       0          9         2   n/a         n/a          n/a             n/a                n/a        7              1.6
  finalize         4       0          3         1   n/a         n/a          n/a             n/a                n/a        3              1.3
  unknown        170       0          0       170   n/a         n/a          n/a             n/a                n/a       41              3.8
  all            233       0         49       184   n/a         n/a          n/a             n/a                n/a       41              5.3

note: dollars are per model only; subagent spend is not included in the token tables
```

There are no Claude transcript records in this window: every recorded session
is a codex one ("no ratios"), and every cost and share cell is `n/a`. This is
the report's true output for the window the RFC measured, and why section 1
stands as that day's figures.

## 3. Report-produced baseline from 2026-12-07T07:00Z

Source: `cw usage-report` output, default text, no `--include-identifiers`.
The window end is fixed at `2026-12-08T16:00:00+00:00`. The first line is the
stderr archive notice. **This is the baseline R5 (#4116) compares against.**

```
$ uv run cw usage-report --since 2026-12-07T07:00:00+00:00 --until 2026-12-08T16:00:00+00:00
2 archived session files may hold in-window sessions; not read (see sessions.<date>.json)
usage report: 2026-12-07T07:00+00:00 to 2026-12-08T16:00+00:00 (UTC, end exclusive)
sessions in window: 180
  with recorded tokens: 155 (recorded 155, partial 0)
  no usage recorded: 25 sessions (unknown, not zero)

By model (sessions per row are distinct, not additive):
  model              sessions  input (incl. cached)       cached  cache write     output  reasoning        total  turns      cost
  claude-sonnet-5-5        99           532,605,160  513,848,298   18,750,574  2,942,588          0  535,547,748  2,801  no price
  gpt-6-luna               20           173,747,154  170,419,456            0    481,361    227,643  174,228,515     20  no price
  claude-haiku-5-5         26           132,812,117  128,497,407    4,313,134    752,048          0  133,564,165    775  no price
  gpt-5.6-luna             10            58,883,060   52,411,136            0    503,266    383,946   59,386,326     66  no price

By stage (tokens only):
  stage        sessions  input (incl. cached)       cached  cache write     output  reasoning        total  turns
  impl               18           173,195,422  170,024,448            0    476,814    224,730  173,672,236     18
  finalize            2               551,732      395,008            0      4,547      2,913      556,279      2
  review_role        10            58,062,980   51,657,472            0    498,343    381,932   58,561,323     64
  fix                 2               820,080      753,664            0      4,923      2,014      825,003      2
  session           125           665,417,277  642,345,705   23,063,708  3,694,636          0  669,111,913  3,576

Pipeline stage cost (input-token equivalents, not dollars):
  Weights: uncached input 1x, cache write 2x, cache read 0.1x, output 5x. Every cache write is weighted at the one-hour 2x because the record does not split tiers.
  Only Claude transcript records are weighted. "no ratios" and "no usage" sessions are left out of cost and share figures, never counted as zero; n/a means nothing to compute from.
  Cost includes subagent spend. Carry = start context x (2 + 0.1 x (turns - 1)), estimated for 125 of 125 costed sessions; carry share is carry over their main-session cost.
  Carry share is an upper-leaning estimate that can exceed 100% for a short session that starts on a warm cache. It is not clamped.
  sessions/ticket counts every session with a ticket id, whatever its usage state; fix-agent and other unticketed sessions are left out.
  stage     sessions  costed  no ratios  no usage         cost  cost share  carry share  subagent share  subagents/session  tickets  sessions/ticket
  plan            17      17          0         0   60,216,180       19.9%        53.2%           70.0%                4.3       13              1.3
  impl            41      19         18         4   36,811,106       12.1%        54.6%           49.2%                0.3       24              1.7
  review          82      53         10        19  177,730,602       58.6%        54.9%           63.1%                5.2       29              2.8
  finalize         9       7          2         0    8,544,387        2.8%        70.4%           23.5%                0.9        8              1.1
  unknown         31      29          0         2   19,964,653        6.6%        41.2%            0.0%                0.0        2              1.0
  all            180     125         30        25  303,266,928      100.0%        53.3%           57.5%                2.9       35              4.3

note: dollars are per model only; subagent spend is not included in the token tables
```

## 4. Method and limits

- **Cost unit.** Input-token equivalents:
  `uncached*1 + cache_write*2 + cached*0.1 + output*5`, where
  `uncached = input_tokens - cached_input_tokens - cache_write_input_tokens`.
  Reasoning is a subset of output and adds nothing. Every cache write is
  weighted at the one-hour 2x, because the record does not split the
  5-minute and one-hour tiers. These are not dollars.
- **Which sessions are weighted.** Only Claude transcript records. Codex
  sessions are counted in "no ratios" and get no cost: cw holds no price
  ratios for them. Sessions with no usage record are counted in "no usage".
  Neither group is ever summed as zero; a figure with nothing to compute from
  is `n/a`.
- **Carry.** `start_context_tokens * (2 + 0.1 * (turns - 1))`, summed over the
  costed sessions that recorded a start context. Carry share is that carry over
  the same sessions' main-session cost (subagents excluded).
- **Carry share leans high.** It is an upper-leaning estimate that can exceed
  100% for a short session that starts on a warm cache, and it is not clamped.
  The recorded start context includes first-turn cache reads, which
  main-session cost weights at 0.1x while carry charges the whole figure at 2x.
- **Stage.** Rows are the pipeline stage stamped on the session at spawn. Fix
  agents and other sessions spawned without a stage are under `unknown`.
- **Sessions per ticket.** Every in-window session whose name carries a ticket
  id, whatever its usage state, keyed by client and ticket. Fix-agent and other
  unticketed sessions are left out. A window edge can cut a ticket's sessions.
- **Durability.** The report reads only the live session state, which is pruned
  at 30 days, and does not read archived session files (the notice on the first
  line of each block counts them). The pasted output above is the durable
  record of this baseline; re-running the same commands later will not
  reproduce it. Section 3 was run after every in-window session had finished.
- **Narrowing changes.** None of the RFC 0022 narrowing changes had landed when
  section 3 was produced: P3 (#4106, apply the worker profile at spawn), P4
  (#4107, narrow the worker skill listing) and R2 (#4113, delta loop rounds)
  were all open.
