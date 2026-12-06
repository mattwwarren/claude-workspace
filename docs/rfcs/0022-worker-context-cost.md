# RFC 0022 — Worker context cost: measure it, narrow it, stop it regrowing

## Summary

A dispatched worker session pays for its start-of-session context twice: once to write it, then again on every turn that re-reads it. Measured on 2026-12-06, that carry is about half of what the Claude-native stage sessions cost, and cw records none of it. This RFC makes the cost visible to every operator, lets a client opt in to a narrower worker context derived from the role bindings it already declares, and stops the two parts cw itself ships (the stage docs and the review loop) from growing without anyone deciding they should.

Four epics. Epic I records usage and start-context size for Claude worker sessions and reports them. Epic II adds an opt-in worker profile: a ceiling on what a worker loads, derived from RFC 0019 bindings plus named extras, enforced as far as each harness can and reported honestly where it cannot. Epic III treats the skills cw ships as a product: a shrink-only size pin, a rule that keeps internal project history out of them, an inventory that sizes the rewrite they need, and distribution inside the release artifact. Epic IV makes the review convergence loop a delta loop, which is what it was meant to be: one full read by the loop vendor, delta rounds after each fix, one full read by the confirm vendor.

The stage-doc rewrite itself is not in this RFC. Epic III produces the inventory that a later design needs to size it.

## Motivation

**The measurement (2026-12-06).** 101 worker sessions and 285 subagent transcripts from two client repos over two days, read from Claude transcript usage fields. Costs are input-token equivalents at each model's own price ratios (cache write 2x at the one-hour tier, cache read 0.1x, output 5x), so they are comparable within a model and are not dollars.

- Every stage session starts at 109K to 136K tokens before its first action. A session started without a stage command starts at about 73K.
- Writing that context and re-reading it every turn is 52% of main-session cost (70% for finalize). Output tokens are 15%.
- A review session's start context, by size: the stage doc 157K characters, the skill listing 67K, instruction files 59K, tool, agent and MCP listings 51K, the output style 10K.
- Subagents are 48% of all spend. Review runs 6.4 subagents per session and 1.9 sessions per ticket; plan runs 3.4 subagents per session.
- By stage, with subagents: review 42%, plan 30%, impl 17%, finalize 9%.

**cw cannot show an operator any of this.** `HarnessCapabilities` declares `usage_source: signal_stop` for claude-native, yet a completed review session from the sample shows `usage: none` and `cost_usd: None`. Codex turns record usage (RFC 0018 C4); opencode records `unavailable`. The numbers above came from a one-off script.

**This was measured and fixed once before, and it grew back.** #1810 (2026-08) attributed worker fixed cost and found the stage docs the largest lever. #1832 cut the five stage docs 12.9%, to 204,700 characters. #1879 split them into core plus on-trigger appendix. Today the five core docs are 560,861 characters and the appendices another 203,130. No test pins their size, so nothing recorded the regrowth as a decision.

**The stage docs are accreted patches, not guidance.** In the four largest stage docs, 54% to 76% of the text sits in paragraphs that cite a ticket number, each doc carries 137 to 198 prohibitions, and the longest paragraphs run 10K to 18K characters. A core/appendix split relocates that text; it does not make it shorter or better reasoned.

**The review loop does the opposite of its intent.** `auto-dev-review.md` (#2787) requires, after every fix cycle, "a full re-review, with the same roster" over "the full `git diff` (never only the fix-commit diff)", and then one more full round on the confirm backend. A delta round exists, with a prior-head basis, carried fingerprints and typed fallback reasons, but only on the review-engine path (RFC 0017). A client with no engine gets a full roster on the full diff every cycle.

**Open tickets this RFC resolves or absorbs.** #3410 (decide whether to cap the worker skill listing; its blocker #1834 closed 2026-11-10 and no decision was recorded) and #1536 (distribute skills without a repo clone; open since 2026-10 with no decision).

## Design

The line this RFC draws: cw measures for everyone and narrows for no one who has not asked. Anything that removes loaded surface from an existing install is opt-in. Anything cw ships to every operator (stage docs, the review loop) is cw's own cost to hold down, with a mechanical check so that a later change which raises it is a visible decision.

### Epic I — Measure

Every worker session on a harness that can report records its token usage and its start-context size, with no opt-in. Start context is the first turn's input: uncached input plus cache write plus cache read. For claude-native the source is the session transcript, read when the session stops, and the record is the same `SessionUsage` codex turns already fill. `cw session show` prints both figures. `cw doctor` gains one line per client, lane and stage with the recent start-context size, so an operator sees their own number without a script. The usage report #3551 specifies gains the start-context and subagent figures, so the attribution in the Motivation section is reproducible from session records and the before and after of every other epic is measured the same way. opencode stays `unavailable`, as today. No spend cap is added (ADR-0021 stands).

### Epic II — Opt-in worker profile

A client may declare a worker profile; a lane may override it wholesale, as it does `pipeline`. Absent, nothing changes. Present, it is a ceiling on what a worker session loads: the MCP servers named by the client's bound roles (`tickets`, `chat`, `knowledge`, `code_host`), plus servers and plugins the operator lists by name, plus the repo's own `.claude/` skills, and no output style. The names live in operator config, never in cw code, so the mechanism is the same for any tracker, chat system or dev tool.

The profile never grants. Codex turns already disable every MCP server outside their target and stay exactly as they are; a listed extra does not widen them. Each harness declares how far it can enforce a profile, beside `tool_narrowing`, and `cw doctor` reports per lane and backend whether the profile is applied, partly applied or not supported. A harness that cannot enforce it runs as it does today and says so; no row parks. The skill-listing half uses the worker-settings keys #3410 identified, and this epic closes that ticket.

### Epic III — Skills as a shipped product

The stage docs and skills in this repo are shipped to every operator and loaded into every worker. Four things follow. Their size is pinned by a test at today's value and may only shrink, core docs and appendices pinned separately, so growth is a reviewed decision. They carry no internal project state: ticket numbers, dated operator notes and incident narrative belong in commits, the changelog and ADRs; a reviewer rule says so and a shrink-only count enforces it while the existing references are worked off. An inventory classifies every ticket-cited rule in the four largest stage docs as enforced by a cw command or gate, still needed as guidance, or obsolete; that inventory sizes the rewrite, which gets its own design. And the skills ship inside the release artifact with a command that materializes them, so the skills an operator runs are the ones that shipped with their `cw` (#1536).

### Epic IV — Delta review convergence

A ticket gets two full reads, bounded. Round 1 is a full review by the loop vendor. Every later loop round is a delta round: verify the prior round's findings, review the change since the prior round's head, and spawn only the reviewers that have open findings or whose file categories the delta touches. When the delta basis cannot be trusted, the round falls back to a full round with a typed reason. The confirm round stays one full read on the other vendor; it is the backstop for a cross-cutting regression a delta round's narrower roster could miss, and it is not delta-scoped.

This lifts the engine path's round basis (`basis.mode`, prior head, carried fingerprints, fallback reasons) to the built-in roster rather than inventing a second mechanism. The ledger records each round's kind, and the review attestation and the PR sign-off section name it, so "reviewed" keeps a checkable meaning. It applies to the claude-native and codex loops; the opencode loop is unchanged.

## Phasing

| Wave | Epic I | Epic II | Epic III | Epic IV |
|------|--------|---------|----------|---------|
| 0 (seams, blocking) | M1 | | K1 · K2 | |
| 1 | M2 · M3 | P1 · P2 | K3 · K4 | R1 |
| 2 | | P3 · P4 | | R2 · R3 · R4 |
| 3 | | | | R5 |

Sprint 1 is measurement, the two pins and the profile's config and declaration: cheap, and it stops growth. Sprint 2 is the profile at spawn, distribution and the delta loop. Sprint 3 is the measured before and after.

## Resolved decisions

Firm leans, decided to unblock sprint breakout. Each is reversible at ticket-hardening if the code contradicts it.

- **D-M1 — Measurement is unconditional.** Usage and start-context size are recorded for every harness that can report them, with no opt-in and no behavior change.
- **D-M2 — Start context is the first turn's input.** Uncached input plus cache write plus cache read of the session's first model turn, stored per session.
- **D-M3 — No spend cap.** ADR-0021 stands; this RFC records and reports cost and adds no ceiling.
- **D-P1 — The profile is opt-in per client.** Absent means today's behavior. A lane's profile replaces the client's wholesale.
- **D-P2 — The profile derives from bindings plus named extras.** MCP servers named by bound roles, plus `extra_mcp_servers` and `extra_plugins`, plus the repo's own `.claude/` skills. The RFC 0019 role set stays closed (D-A2).
- **D-P3 — A ceiling, never a grant.** No harness loads more because a profile exists. Codex turns keep their current MCP disablement and extras do not widen them.
- **D-P4 — Declared, reported, never parked.** Each harness declares its context-narrowing level; `cw doctor` reports applied, partly applied or not supported; an unsupported harness runs as today.
- **D-P5 — No output style for workers on an opted-in client.**
- **D-P6 — The skill listing is narrowed through worker settings.** The keys #3410 names are set at spawn for an opted-in client; this RFC is the decision #3410 asked for.
- **D-K1 — Stage-doc size is shrink-only.** Core docs and appendices are pinned separately at their current sizes; raising a pin is an explicit change to the test.
- **D-K2 — The rewrite is out of scope.** This RFC ships the inventory; the rewrite gets its own design once the inventory exists.
- **D-K3 — Published skills carry no internal project state.** No ticket numbers, dated operator notes or incident narrative in shipped skills and commands; a reviewer rule plus a shrink-only count per doc.
- **D-K4 — Skills ship as package data.** The wheel carries the skills, commands and helper scripts, and a `cw` command materializes them; chosen over a plugin marketplace because it is harness-neutral and binds skill version to CLI version.
- **D-R1 — Two full reads, bounded.** Round 1 on the loop vendor and the confirm round on the other vendor are full; nothing else is.
- **D-R2 — Later loop rounds are delta rounds.** Verify prior findings, review the change since the prior round's head, roster limited to reviewers with open findings or touched file categories.
- **D-R3 — Full-round fallback with a typed reason.** An untrusted delta basis falls back to a full round and records why, reusing the engine path's fallback reasons.
- **D-R4 — Lift the engine's basis, do not add a second one.** The built-in roster uses the same round-basis model as the engine path.
- **D-R5 — The round kind is attested.** The ledger, the review attestation and the PR sign-off name each round as full or delta.
- **D-R6 — The confirm round is not delta-scoped, and the opencode loop is unchanged.**

## Tickets

### M1 — Record usage and start-context size for Claude worker sessions

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** claude-native declares `usage_source: signal_stop`, but a completed worker session shows `usage: none` and `cost_usd: None`, so the largest share of spend is unrecorded. This ticket reads the session transcript's usage fields when the session stops and fills the same `SessionUsage` record codex turns fill, plus a start-context figure.
- **Scope:** D-M1, D-M2, D-M3
- **Acceptance:**
  - A completed claude-native worker session has a `SessionUsage` record with input, cached input, cache write and output tokens summed over its turns, each model turn counted once.
  - The session records its start-context size per D-M2.
  - A session whose transcript is missing or unreadable records the `unavailable` state with a reason, never zero.
  - Subagent transcripts of the session are summed into a separate figure on the same record.
  - `TicketTask.total_tokens` includes claude-native sessions.

### M2 — Show start context in `cw session show` and `cw doctor`

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** M1
- **Context:** An operator needs their own number without a script. This ticket prints the M1 figures per session and adds one advisory doctor line per client, lane and stage.
- **Scope:** D-M1, D-M2
- **Acceptance:**
  - `cw session show` prints start-context size and the usage breakdown, and `--json` carries them.
  - `cw doctor` prints one line per client, lane and stage with the median start-context size of recent sessions and how many sessions it covers.
  - The doctor line never fails or warns; with no recorded sessions it says so.

### M3 — Start-context carry in the usage report, and the baseline

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** M1
- **Context:** The Motivation numbers came from a one-off script over raw transcripts. #3551 already specifies `cw usage-report`, a per-model, per-stage report over recorded usage with one source of truth; this ticket adds the figures this RFC needs to that report rather than building a second reader, and records the baseline. It assumes #3551 is pulled into this milestone and lands first.
- **Scope:** D-M1
- **Acceptance:**
  - The usage report prints, for a window of days: sessions and cost per stage, start-context carry share, subagent share, and sessions per ticket per stage.
  - The cost unit and its ratios are stated in the output, and an `unavailable` session is never counted as zero.
  - No second reader of session usage is added beside the report.
  - A findings doc under `docs/` records the 2026-12-06 baseline produced by the report.

### P1 — Worker profile config model and resolver

- **Epic:** II
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** none
- **Context:** No config says what a worker session should load. This ticket adds the opt-in profile block on the client and lane, and a resolver that returns the server set, plugin set and skill sources for a spawn.
- **Scope:** D-P1, D-P2, D-P3
- **Acceptance:**
  - A client with no profile resolves to "no profile", and every existing `clients.yaml` loads unchanged.
  - A profile resolves to the servers named by the client's bound roles for that harness plus `extra_mcp_servers`, and the plugins in `extra_plugins`.
  - A lane profile replaces the client profile wholesale.
  - An unknown key or an extra that names a server the harness config does not declare fails at config load with the offending name.
  - `config/CONFIG_REFERENCE.md` documents the block.

### P2 — Context-narrowing capability and doctor report

- **Epic:** II
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** P1
- **Context:** Whether a harness can enforce a profile is a backend fact that today would become a branch in spawn code. This ticket declares it on `HarnessCapabilities` beside `tool_narrowing` and reports it.
- **Scope:** D-P3, D-P4
- **Acceptance:**
  - Each harness declares a context-narrowing level for MCP servers and for skills.
  - `cw schema show harness-capabilities` shows the new field.
  - For a client with a profile, `cw doctor` reports per lane and backend: applied, partly applied (naming what is not narrowed) or not supported.
  - No dispatch gate reads the field; a test pins that an unsupported harness does not park a row.

### P3 — Apply the profile at claude-native worker spawn

- **Epic:** II
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** P1, P2, M1
- **Context:** The worker spawn passes `--bg`, a permission mode, a model, an effort and disallowed tools, and nothing that narrows context. This ticket makes an opted-in client's spawn load only the resolved MCP set and no output style.
- **Scope:** D-P2, D-P3, D-P5
- **Acceptance:**
  - With a profile, the spawn carries an MCP config holding exactly the resolved servers and loads no others.
  - With a profile, the worker session has no output style.
  - Without a profile, the spawn argv and worker settings are byte-identical to today's.
  - A bound `tickets` server is proven reachable from a profiled worker.
  - The M3 script shows the start-context change on a profiled client, recorded in the PR.

### P4 — Narrow the worker skill listing through worker settings

- **Epic:** II
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** P1, M1
- **Context:** #3410 identified the worker-settings keys that bound the skill listing and left the decision open; #1834 measured the saving at about 7.5K tokens per worker session. This ticket sets those keys for an opted-in client and closes #3410.
- **Scope:** D-P2, D-P6
- **Acceptance:**
  - With a profile, the worker's skill listing holds the repo's own `.claude/` skills and those of `extra_plugins`, and no others.
  - Every skill a stage doc invokes by name is proven invocable from a profiled worker.
  - Without a profile, worker settings are unchanged.
  - The before and after listing size is recorded with `scripts/measure_skill_catalog.py`.

### K1 — Shrink-only size pin for stage docs and appendices

- **Epic:** III
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** The stage docs were cut to 204,700 characters in 2026-08 and are 560,861 today, with no test that recorded the growth. This ticket pins each stage doc and each appendix at its current size.
- **Scope:** D-K1
- **Acceptance:**
  - A test fails when any `auto-dev-*.md` core doc or appendix exceeds its pinned size, and prints the doc, its size and the pin.
  - A doc that shrinks fails the test until its pin is lowered to the new size, so the pin tracks reality.
  - The pins live in one place and the test names the file to edit.

### K2 — Keep internal project state out of published skills

- **Epic:** III
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** In the four largest stage docs, 54% to 76% of the text sits in paragraphs citing a ticket number, and the repo has no reviewer guidance against it. This ticket adds the rule the internal reviewers read and a count that can only fall.
- **Scope:** D-K3
- **Acceptance:**
  - `.claude/review-extras.md` exists and states that shipped skills and commands carry no ticket numbers, dated operator notes or incident narrative, and says where that history belongs.
  - A test counts ticket references per shipped skill and command doc and fails when any count rises above its pin.
  - A new shipped skill or command doc has a pin of zero.
  - The rule is delivered to the codex reviewer roles by the same channel as other review policy.

### K3 — Inventory the ticket-cited rules in the stage docs

- **Epic:** III
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** K2
- **Context:** The stage docs need a rewrite whose size cannot be estimated until each accreted rule has a disposition. This is a findings ticket: it changes no stage doc.
- **Scope:** D-K2
- **Acceptance:**
  - A findings doc lists every ticket-cited rule in `auto-dev-plan.md`, `auto-dev-impl.md`, `auto-dev-review.md` and `auto-dev-finalize.md` with one disposition: enforced by a named cw command or gate, still needed as guidance, or obsolete.
  - Each "enforced" row names the command or test that enforces it.
  - The doc totals characters per disposition per stage doc.
  - No stage doc is edited.

### K4 — Ship skills in the release artifact

- **Epic:** III
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** none
- **Context:** A release install carries no skills; `scripts/install-skills.sh` symlinks them from a local checkout, so a clone is a runtime dependency and skill version is unbound from CLI version (#1536). This ticket ships them as package data with a command that materializes them.
- **Scope:** D-K4
- **Acceptance:**
  - The built wheel contains the skills, commands and helper scripts a dispatched worker loads.
  - A `cw` command installs them from the installed package into the user's Claude config, and reports what it wrote.
  - A release install followed by that command passes `cw doctor`'s skills check with no checkout present.
  - `docs/INSTALL.md` documents the release path; the checkout symlink path remains for contributors.
  - The CI package-smoke job exercises the command.

### R1 — Round basis for the built-in roster

- **Epic:** IV
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** none
- **Context:** The delta basis (mode, prior head, carried findings, fallback reason) exists only for engine rounds (#3727). The ledger's `RoundKind` already has `loop`, `confirm` and `delta`, the last used by engine delta rounds and by `delta-confirm`. This ticket makes the basis available to a built-in-roster round and records, on the round, whether it was a full or a delta read and its prior head, without changing what the existing kinds mean.
- **Scope:** D-R3, D-R4, D-R5
- **Acceptance:**
  - A `cw review converge` command returns the basis for the next built-in-roster round: full for round 1, delta with the prior round's head afterwards.
  - The basis is full, with a typed fallback reason, when the prior head is not an ancestor of HEAD, the ledger is unreadable, or the prior round did not complete.
  - Each `RoundRecord` stores its kind and, for a delta, its prior head.
  - The engine path's behavior is unchanged, pinned by its existing tests.

### R2 — Delta loop rounds on the claude-native review lane

- **Epic:** IV
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** R1, K1
- **Context:** `auto-dev-review.md` requires a full roster on the full diff after every fix cycle. This ticket replaces that with a delta round per R1's basis. It rewords a contract passage, so it is hardened before dispatch.
- **Scope:** D-R1, D-R2, D-R3, D-R6
- **Acceptance:**
  - After a fix cycle in clean mode, the loop round reviews the diff from the prior round's head and verifies each prior finding, and does not re-review the full diff unless the basis is full.
  - The delta roster is the reviewers with open findings plus those whose file categories the delta touches; the selection is computed by a `cw review` command, not by prose.
  - A full-basis fallback runs today's full round and records its reason.
  - The confirm round is unchanged.
  - The stage doc is no larger than its K1 pin after the change.

### R3 — Delta loop rounds on the codex review lane

- **Epic:** IV
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** R1
- **Context:** The codex fix loop re-reviews after each fix cycle. Whether each re-review covers the full diff is to be confirmed at hardening; if it does, this ticket applies R1's basis there.
- **Scope:** D-R1, D-R2, D-R3, D-R6
- **Acceptance:**
  - A codex loop round after a fix cycle runs on R1's basis: delta when trusted, full with a recorded reason otherwise.
  - The codex confirm round is unchanged.
  - Codex token usage per ticket before and after is recorded from `SessionUsage`.

### R4 — Attest the round kind

- **Epic:** IV
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** R1
- **Context:** Once loop rounds differ in scope, an attestation that says only "reviewed" hides which read happened. This ticket carries the round kind into the attestation and the PR sign-off.
- **Scope:** D-R5
- **Acceptance:**
  - `cw review attestation check` output names, for the converged ledger, the count of full and delta rounds and that the confirm round was full.
  - The PR `## Review sign-off` section, where enabled, states the same.
  - A ledger written before this change reads as all-full.

### R5 — Measure review spend before and after

- **Epic:** IV
- **Wave:** 3
- **Sprint:** 3
- **Depends on:** M3, R2, R3
- **Context:** Review was 42% of spend at the baseline, with 1.9 sessions per ticket and 6.4 subagents per session. This findings ticket re-runs the M3 script after the delta loop has run on real tickets.
- **Scope:** D-M1, D-R1
- **Acceptance:**
  - A findings doc reports review share of spend, subagents per review session and confirm-round findings rate, before and after, from the M3 script.
  - It reports how many delta rounds fell back to full, by reason.
  - It states whether any confirm round found a blocker that a delta round's narrower roster could have missed.

## References

- `src/cw/native_daemon.py:470` — the worker spawn argv: `claude --bg --permission-mode` plus extra args; nothing narrows context.
- `src/cw/spawn.py:488` — `_build_hook_settings`, where worker settings are built and where #3410 places the skill-listing keys.
- `src/cw/claude_review/_runner.py:84` — the existing lean Claude launch for confirm reviewers (`--setting-sources ""`, `--strict-mcp-config`, `--disable-slash-commands`).
- `src/cw/models/capabilities.py:38` — `ToolNarrowing`; `:46` `UsageSource`; `:65` `HarnessCapabilities`, where the narrowing declaration is added.
- `src/cw/models/usage.py:88` — `SessionUsage`, the record codex turns fill and M1 fills for claude-native.
- `src/cw/doctor/capabilities.py:299` — `_check_harness_capabilities`, the doctor check P2 extends.
- `src/cw/tracker_io/_argv.py:120` — `_disable_others`: codex turns disable every MCP server outside their target.
- `src/cw/codex_impl/_argv.py:18` — codex IMPL enables no MCP server.
- `src/cw/opencode_runner.py:211` — the opencode argv; cw passes no MCP config.
- `src/cw/review_engine/prior.py:32` — `DELTA_INSTRUCTIONS` and the engine delta basis R1 lifts.
- `src/cw/models/engine_round.py:21` — `EngineRoundBasis`.
- `src/cw/review_convergence/_models.py:28` — `RoundKind` (`loop`, `confirm`, `delta`); `:364` `RoundRecord`; `:431` `ConvergenceLedger`.
- `src/cw/review_convergence/_engine.py:603` — where an engine delta round is recorded as `kind="delta"`.
- `src/cw/reconcile/harvest_usage.py` — the usage harvest that marks a session `unavailable`; M1's claude-native read sits beside it.
- `.claude/commands/auto-dev-review.md:586` — the clean-mode rule that every fix cycle gets a full re-review over the full diff.
- `.claude/commands/auto-dev-review.md:633` — the confirm step: one independent full round.
- `.claude/commands/auto-dev-review.md:78` — reviewer-set selection by size, the roster R2's delta selection narrows.
- `docs/token-attribution-2026-08.md` — the #1810 assessment and its drafted stage-doc diet.
- `docs/skills-catalog-budget-2026-11.md` — the #1834 findings on skill-listing delivery.
- `scripts/measure_skill_catalog.py` — the existing measurement script M3 sits beside.
- `scripts/install-skills.sh` — the checkout-symlink install K4 supplements.
- `docs/adr/0021-claude-confirm-spend-is-uncapped-by-decision.md` — the standing no-cap decision D-M3 keeps.
- `docs/adr/0022-a-clean-default-branch-merge-never-causes-a-review.md` — the tip rule and `delta-confirm`, which R1 must not disturb.

## Handoff Brief

**Authored:** 2026-12-06 at 6f67ad341
**Exit:** 1 sprint block

### Decisions

See `## Resolved decisions`. The ids are stable and cited from each ticket's `Scope:`.

### Rejected approaches

- **Strip all skills and MCP servers from workers** — the operator needs tracker, chat and other dev tools reachable to guide agents; an allowlist derived from bindings keeps them.
- **Lean by default with opt-out** — removes loaded surface from every existing install on upgrade, and a tool an agent relied on would vanish silently.
- **Measure only** — leaves every operator to hand-trim plugin lists with no mechanism.
- **Fail closed on a harness that cannot enforce the profile** — opting in would break any client with an opencode lane.
- **Full parity now (widen codex turns, write per-run opencode config)** — reverses the codex IMPL "no MCP server enabled" posture and depends on an unprobed opencode surface.
- **An open fifth binding role** — rewords RFC 0019 D-A2; named extras cover the need.
- **One full read (delta-scoped confirm)** — gives up the second vendor's read of the whole change.
- **Tiered confirm** — two confirm shapes to specify, test and attest.
- **Stage-doc rewrite inside this RFC** — its size is unknown until the inventory exists.
- **Core/appendix split as the Epic III deliverable** — done once in #1879; it relocates accreted text and the docs regrew.

### Evidence

See `## References`.

### Do not re-adjudicate

- **Cut from scope:** a spend cap (ADR-0021); enabling extra servers on codex turns; per-run opencode config; the opencode review loop; the stage-doc rewrite.
- **Deferred:** the stage-doc rewrite → its own design, by the operator, after K3's inventory lands.
- **Deferred:** whether codex re-reviews cover the full diff → confirmed at R3 hardening.
- **Exit choice:** Exit 1 because four epics with contract changes and a decision record belong in the RFC series, and Epic IV must be hardened before dispatch.

### Orchestrator brief

- **Drives:** `sprint-buildout` on this RFC, then `cw dev-queue` dispatch by sprint.
- **Gates:** `sprint-buildout`'s Approve/Abort; `/harden-ticket` before dispatching R1, R2, R3, R4 and K4 (contract and public-surface tickets); the operator's review of K3's inventory before any rewrite is designed.
- **Terminal state:** every ticket shipped, R5's findings doc merged, #3410 and #1536 closed.

## Issues

Issues: epics #4097 (I), #4098 (II), #4099 (III), #4100 (IV); tickets M1 #4101, M2 #4102, M3 #4103, P1 #4104, P2 #4105, P3 #4106, P4 #4107, K1 #4108, K2 #4109, K3 #4110, K4 #4111, R1 #4112, R2 #4113, R3 #4114, R4 #4115, R5 #4116.

Milestone: https://github.com/mattwwarren/claude-workspace/milestone/28

Pulled in: #3551 (`cw usage-report`; land before M3, which extends it), #3729 (delta re-review for an autofix-only commit; land after R1, in sequence with R2), #1089 (project-scope rule for installed commands; land with or before K4).

Sequence with: #3099 (one write protocol for the convergence ledger; R1 changes the ledger it consolidates), #3145 (re-check of deferred findings on a later round; same "verify prior findings" semantics as R2). Absorbed: #3410 (closed by P4), #1536 (closed by K4).
