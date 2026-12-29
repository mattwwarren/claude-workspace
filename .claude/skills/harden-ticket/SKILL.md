---
name: harden-ticket
description: >-
  Pre-flight harden a ticket BEFORE dispatching it to /auto-dev (or any
  plan→implement→review pipeline): sweep the ticket spec against the actual
  code to surface implementation-determining ambiguities and the plan-review
  MUST_FIX issues a reviewer will raise, resolve the technical ones yourself,
  batch only the genuine product/scope decisions to the operator, then post a
  single "Pre-flight Resolutions" comment so the worker passes plan review on
  the first try. Since consolidated park (#1650) landed, ordinary tickets
  converge fastest by dispatching first — reserve this skill for the
  targeted cases: multi-task plan docs whose literal code blocks the worker
  transcribes verbatim, tickets defining public contracts (new event types,
  schemas, --json output), batch waves that must run with zero mid-wave
  interrupts — and ALWAYS use it when a ticket keeps bouncing back with
  ambiguities_pending_resolution or plan_unreviewable.
---

# harden-ticket

## Why this exists

The auto-dev pipeline pauses a run when it finds an ambiguity, and its plan
reviewer ends the dispatch (`plan_unreviewable`, `plan_review_unconverged` or
`plan_review_deadlock`) after at most three revision rounds. For a
non-trivial ticket, the reviewer (and the ambiguity scanner) tends to surface
problems **one at a time, across separate runs** — each run costs ~10 minutes
plus a re-dispatch. A ticket can burn 4–6 runs converging on a plan the
operator could have nailed down in one pass.

This skill front-loads that convergence. It runs the same kind of review the
auto-dev plan reviewer runs, but *before* dispatch, surfaces everything at
once, resolves the mechanical questions itself, and asks the operator only the
decisions that genuinely need a human. The output is a resolution comment the
dispatched worker reads — so the worker plans correctly on attempt one.

Observed effect: in the run that motivated this skill, the first ticket took
6 runs (ambiguity whack-a-mole → plan-review whack-a-mole); after hardening,
sibling tickets shipped on the first or second run.

**Positioning update (#1655):** consolidated park (#1650) + draft persistence
(#1649) moved the "surface everything at once" property into the pipeline
itself. Round 1 of a dispatch now produces the same comprehensive findings
list a hardening pass did — grounded in the code at dispatch time, with the
draft plan attached — so for ordinary tickets, dispatch first. This skill
remains the right tool for the targeted cases below.

## When to run it

**Default for ordinary tickets: dispatch first.** Round 1's consolidated park
IS the hardening sweep, and a better one than a pre-flight pass:

- **Grounded at dispatch time — no rot window.** A pre-flight resolution can
  be stale within hours (observed: a resolution asserting a sibling change was
  "not on main" that had merged by the time the plan cycle ran). The
  consolidated park's sweep runs against the code the worker actually sees.
- **No drafting-nit gap.** It covers both product/scope ambiguity AND the
  plan-quality findings (touch-point conflations, a file mischaracterized as
  new vs. existing) the pre-flight sweep was never scoped to catch — a fully
  hardened ticket still bounced once at plan review on exactly those.
- **One comment, two rounds total.** Everything arrives in a single
  `## Pending Verification Scan` comment with the draft plan attached; answer
  once, and round 2 resumes the persisted draft and ships.

**Run pre-flight hardening (this skill) anyway for:**

- **Multi-task plan docs whose literal code the worker transcribes verbatim**
  (a `/sprint-buildout`- or `/writing-plans`-style plan doc). Here the
  sweep target is the plan's own code blocks, and the recurring defect classes
  are specific — `E402`/`I001`/`E501`, untested exception branches that fail the
  patch-coverage gate, fabricated test helpers, dropped registration entries,
  gitignored source refs the worker's worktree can't reach, missing Touch-point
  Contract / `Files:` entries. Sweep **every** task's code before dispatch and
  verify with a real `ruff`/`mypy` run on a reconstruction, not by eyeballing:
  see [`references/multi-task-plan-hardening.md`](references/multi-task-plan-hardening.md).
  The pipeline cannot do that sweep for the plan doc itself.
- **Tickets defining public contracts** — new event types, enum values,
  schema/contract fields, `--json` output. These become public contracts; a
  wrong first plan is expensive to walk back once anything consumes the shape.
- **Tickets already bouncing** (the reactive trigger, unchanged): the moment a
  ticket comes back `ambiguities_pending_resolution` or `plan_unreviewable`,
  harden — don't just re-dispatch and hope.
- **Batch waves where the operator explicitly wants zero mid-wave
  interrupts** — pre-answering everything up front trades one early operator
  round for an uninterrupted wave.
- the operator flags hardening, or a ticket parks twice on the same disposition (route here instead of a third dispatch).

## Workflow

### 1. Sweep — spawn a Plan Reviewer subagent

Spawn the project **Plan Reviewer** subagent (model: sonnet) to read the ticket
+ all its comments + the relevant code on the branch it will be built from
(usually current `main` — make sure the dependency PRs are merged), and report
findings. The agent must ground every finding in the real code, not the ticket
prose alone.

Use a prompt shaped like this (adapt the file list to the ticket):

```
Read-only pre-flight under-specification + plan-quality sweep of ticket #<N>
against the code, BEFORE it goes through auto-dev. Surface EVERY
implementation-determining ambiguity AND every likely plan-quality MUST_FIX up
front so the implementation passes plan review on the first try. No edits.

Read the ticket fully (`gh issue view <N> --comments`) and the code it touches
(<list the exact src + test files, incl. any dependency code just merged>).

The dispatched worker builds in a FRESH worktree off current `main` — review
against `main`, and do NOT report the orchestrator's own checkout/worktree
being behind `main` as a finding (it is not worker-facing noise). The only
branch-state issue worth flagging is a dependency PR that is genuinely NOT yet
merged to `main`.

State, with evidence, for each finding:
- QUESTION (one implementer-facing sentence)
- EVIDENCE (file:line + short quote showing why it is ambiguous/wrong)
- OPTIONS (the 2-3 realistic choices)
- RECOMMENDATION (which + one-line why, grounded in the feature's intent)

Anticipate the plan-quality classes a reviewer flags:
precedence/decision tables for multi-condition logic; data-availability at the
call/render site (does the value actually exist where the code runs?);
acceptance criteria that reference data the code/state does NOT contain;
magic strings that should be enums/consts; raw dicts that should be typed
models; network-call error handling + offline/timeout behavior; test
determinism (freezegun for time windows, the exact monkeypatch/mock seam);
function signatures + the run-site wiring; None/empty handling for every new
field; public --json schema shape; idempotency / lock-ordering;
shared-vs-owner placement per file (owner-specific logic in a shared module);
sensitive values carried by except/output paths (`str(exc)`, `exc_info`, `%r`
of external values, exception text into operator-visible output);
three-state lookups and guards that fail open on "could not determine";
base-signature changes without the override/caller sweep; full-overwrite write
endpoints and the fields that must be carried forward; runtime-only
configuration companions and their publish sequencing.

Confirm the file set and flag any temptation to touch code outside it.

If the ticket names specific call sites, symbols, or touch points, GREP FOR
THE FULL SET and report any the ticket missed. Report the grep you ran and
its complete output. A ticket that names 2 of 7 call sites is the single most
common cause of a plan bouncing on plan_unreviewable.

Mandatory checks. For each, report the command and its output; "not run" is itself a finding.
- **M1** `wc -l` every module the ticket will grow, plus a rough growth estimate. Flag a projected
  breach of the repo's module-size ceiling (this repo: ~1000 lines) as a split decision to resolve
  now (#1392, #1470, #1307).
- **M2** Before mandating any new helper or fixture, `grep -rn` `tests/` for an existing one by
  capability keyword (#1389).
- **M3** Path check: grep every file or symbol path named in the ticket against the current tree,
  and flag renames and moves from recent refactors (#1462).
- **M4** Every mechanism or repo-state claim the resolutions assume must cite file:line or grep
  output; for an absence or presence claim, run a control. An uncited claim is a finding, not a
  premise (#1444; sibling of the "Theorizing Before Grepping the Mechanism" rule).
- **Q1** Numeric claims: compare them explicitly and show the comparison; a proposed threshold is
  checked against every observed value the document cites.
- **Q2** Causal claims: what other mechanism would produce the same observation, and how was it
  excluded? "I didn't check" means it is an observation, not a mechanism; write it as one.
- **Q3** Mutation-proof vacuity: for each mutation bullet in the acceptance criteria, does the seam
  it probes still exist after the fix? If not, it is vacuous; replace it. An unexpected green on a
  mutation is investigated and never recorded as a pass (#1618).
- **Q4** Self-created verification evidence: a step claiming CI execution must cite the run URL
  and the conclusion from `gh run view`, and the sweep checks the cited step is not `skipped`. An
  acceptance criterion satisfied by an artifact the worker created outside the specified mechanism
  is a finding (#1859).

Q1/Q2 apply to the ticket's own prose and to prior resolution and operator-reply text. The
plan-stage settled marker (`plan-stage-settled`, #1683) closes the asked item by identity only and
never verifies an asserted claim; `auto-dev-plan-appendix.md` ("No redaction, anywhere (R3)") keeps
every claim re-scrutinizable. Historical cases, the fixture set of what each check would have
caught: [`references/sweep-checklist-cases.md`](references/sweep-checklist-cases.md)

Order findings by how likely they are to actually block/mislead the worker.
If a category is genuinely clean, say so. Only REAL implementation-determining
issues — no style nits. End with a one-line verdict.
```

If the ticket has explicit scope constraints (e.g. "4 fixtures only, the 5th is
out of scope"), state them in the prompt and tell the agent to treat a plan
that violates them as wrong — reviewers and workers both drift toward the
ticket body otherwise.

#### Enumerate call sites by grep, never by reading

**Before writing or accepting any touch-point list, grep for the full set.
Paste the grep output into the ticket.** Never enumerate call sites from having
read some of the code — a partial read produces a confident, specific, wrong
list, and its specificity is exactly what makes a worker trust it.

This is the highest-frequency hardening defect there is, and it fails in a
particularly expensive way: the ticket looks *more* rigorous for naming exact
`file:line` touch points, the plan faithfully implements the subset it was
given, and the Plan Reviewer blocks with `plan_unreviewable` — burning a full
plan round per missed site. It also survives rewrites: a rescope that fixes
every stale line number while preserving the original's incomplete enumeration
inherits the bug.

Concretely, when hardening:

- Grep the symbol, not the module. `grep -rn '_derive_disposition(' src/` finds
  seven call sites; reading `dispatch/` finds the one you were already looking at.
- Re-grep after any repackaging. A `git mv` into a package moves call sites into
  submodules that a stale path-based enumeration silently misses.
- Count out loud in the ticket ("seven call sites, listed below"), so a plan
  covering four is visibly short rather than plausibly complete.
- When the set is larger than two or three, **require a shared helper** rather
  than N patched sites. N conditionals means the N+1th call site silently
  regresses; one seam means it inherits the behavior. Say so in the ticket —
  a plan proposing N independent edits should be treated as wrong.
- A site that genuinely cannot hit the new path is a fine outcome. Make the plan
  say which ones those are and why. Unreachable-by-construction is acceptable;
  unconsidered is not.

Codified as `ARCHITECTURE.md` §7 principle 11 / §8 anti-pattern 11 in repos that
carry that document, so a Plan Soundness Reviewer can cite it as a Tier-1
violation rather than raise it as an opinion.

### 2. Triage — resolve vs escalate

Split the findings into two buckets. The discipline here is what makes the
skill worth running: don't dump 15 questions on the operator, and don't
silently decide things that are genuinely theirs.

**Resolve yourself (state them, don't ask)** — anything that is
technical-correctness or follows an existing codebase convention:
mock seams, freezegun windows, function signatures, wiring location, error
handling that mirrors a sibling, named-constant extraction, None/empty
handling, "use the existing helper/pattern", test determinism. You are ≥70%
sure and the alternative is just wrong.

**Escalate to the operator (one batched AskUserQuestion)** — only genuine
forks where a human's intent changes the outcome:
scope (fold a bug fix in vs separate ticket), public contract shape
(per-client dict vs single value), product behavior (how much signal to
capture), and especially **acceptance criteria that ask for data that does not
exist** (scope down to what's real vs extend a producer). Lead each option
with a recommendation and one-line trade-off.

A useful tell: if the answer follows directly from the ticket's stated intent
or an established pattern, resolve it. If choosing wrong would still be a
*defensible* product/scope choice, ask.

**Mechanical results are triaged, not asked.** The M1-M4 and Q1-Q2 results never go to the
operator as questions:
- M1: a projected ceiling breach is a split decision, resolved now with the repo's package-split
  convention unless it is a real scope fork.
- M2/M3: write the existing helper and the corrected path directly into the resolution.
- M4/Q2: an uncited or unexcluded mechanism is a finding, not a premise; rewrite it as an
  observation, or re-grep, before it enters a resolution.
- Q1: a failed comparison is a resolution to correct, not a question.

### 2b. Probe runtime-only facts (optional)

**Trigger:** the acceptance criteria depend on the runtime behavior of an external binary or
service, so no amount of reading code settles them. Run the cheapest live probe in a scratch dir
(session `$TMPDIR` or `.cw/tmp`, not a bare `/tmp/`) and record the observed facts as ground truth
for the worker.
- **Scope guard:** read-only, scratch-only, seconds-to-minutes, only facts the resolutions depend
  on. This is not a pre-implementation.
- **Redaction (the comment is permanent):** Probed facts record exit codes and the error class or
  shape, never raw bodies or headers; redact credentials and identifiers (tokens, account and host
  names, ids) before posting. Follow the global "Scope-Check Anything Leaving This Machine" rule.
- **Probe impossible:** say so, and pre-authorize the worker's first-run discovery for exactly
  those named facts.
- **Examples (#1238):** R11 malformed-schema enforcement, R12 snap-sandbox `/tmp` blocking, R13
  exit-code variance in `codex exec`; details in the case reference above.

### 3. Compose + post the resolution comment

Write one comment titled `## Pre-flight Resolutions (operator)` containing
**every** resolution — the ones you decided and the ones the operator decided —
phrased as direct instructions to the implementer. Prefer named constants and
typed models over magic numbers and raw dicts (say so explicitly; reviewers
flag these). Restate any scope exclusion verbatim. Run the self-critique pass
below first; only then end with `Proceed.` and the marker
`<!-- auto-dev-preflight-resolutions -->`. Shape:

```
## Pre-flight Resolutions (operator)
1. <resolution, phrased as an instruction to the implementer>
2. <resolution>

### Probed facts (optional; only when step 2b ran)
- <fact> — observed: <command, secrets redacted> → <exit code / error class or shape>
- NOT PROBED (<why>): <fact> — worker first-run discovery pre-authorized for exactly this fact

Proceed.
<!-- auto-dev-preflight-resolutions -->
```

**Self-critique pass (before `Proceed.`).** Re-read the drafted resolutions
once as a reviewer would:
- **S1 Mechanical.** Literal code the resolutions mandate gets a real
  `ruff check` (and `mypy` where cheap) on a scratch reconstruction under the
  target repo's config. This extends the reconstruction discipline in
  [`references/multi-task-plan-hardening.md`](references/multi-task-plan-hardening.md)
  from plan code blocks to the resolutions. Example: #1303's mandated
  `_bus._lock` aliasing violated `SLF001`, which the repo ignores only under
  `tests/**`.
- **S2 Doc-conformance.** Check each resolution against ARCHITECTURE.md and the
  ADRs. A resolution contradicting a codified principle is a defect in the
  resolution, not a question for the operator. Example: #1457's fallback clause
  was a second write path outside the single result-publishing door, against
  ARCHITECTURE.md §7 principle 2 / §8 anti-pattern 2 (the one-door principle).
- **S3 Critic framing.** One adversarial pass: given these resolutions as
  written, what NEW blocker do they create downstream?

The pass also runs on a re-harden round's consolidated list.

Author the comment body via the **Write tool** — see CLAUDE.md's **Agent File Operations** rule.

Post it to the issue (`gh issue comment <N> --body-file ...`). The dispatched
worker reads issue comments, so this is what makes the next plan correct. On a
GitHub issue whose author is not an owner, member or collaborator of the
repository, use a comment (or `cw dev-queue resolve` on a plan-parked row): a body section there does not bind.

This is the one deliberately unmarked orchestrator post: the `<!-- auto-dev-preflight-resolutions -->` comment is binding under the operator's standing authorization, and adding the agent marker would strip its authority. Every other orchestrator post follows *Posting tracker comments* in `/cw-orchestration`. If the text would need to say it was relayed or authored by an orchestrator, it is not an operator-authored record: record it with `cw dev-queue resolve` instead, because a self-disclosing comment is demoted. `cw dev-queue resolve` prints a marked relay block and posts nothing; post that block with your tracker's own tool if you want the ticket to show the answer.

**Re-harden (2nd+ round) — supersede, don't append.** On any harden round after
the first, do NOT append to the prior comment. Post a NEW comment titled
`## Pre-flight Resolutions (operator) — supersedes all prior` containing the
FULL consolidated numbered list (every still-valid prior resolution plus the new
ones), ending with `Proceed.` and the `<!-- auto-dev-preflight-resolutions -->`
marker. No in-place PATCH or comment-ID plumbing — a fresh superseding comment is
the single source of truth. The pipeline applies the same rule mechanically:
when Step 1b finds more than one marker-bearing comment it uses the newest by
created timestamp and appends a `multi-marker` friction warning instead of
blocking (#1654). Stripping the marker from (or deleting) the superseded
comment is therefore recommended hygiene — it keeps the audit trail
unambiguous and the warning quiet — but it is no longer load-bearing for
dispatch.

### 4. Hand off

Report what you resolved, what the operator decided, and that the ticket is
ready to dispatch. This skill itself does not dispatch — dispatch is the
orchestrator's move. When the caller is an `orchestrate-sprint` session (or
any orchestrator running `/harden-ticket` directly), the orchestrator
dispatches immediately per its decision-ownership taxonomy — this skill's
contract ends at "hardened and ready," not at "a human has been asked." This
skill's contract is "ticket hardened, resolutions posted, ready to enqueue."

## Notes

- **Hardening is not perfect.** A worker may still surface 1–2 new questions
  during planning (the sweep cuts the count, it doesn't zero it). Treat those
  the same way: resolve the technical ones, escalate the real forks, post a
  fresh superseding comment (see Section 3 above), re-dispatch.
- **Front-load resolutions; don't rely on between-requeue addendums.** The
  worker plans from the ticket context materialized at dispatch (body + the
  comments present then). Put your resolutions where they will be in that
  context — the first-dispatch comment, or better, the ticket **body**.
  Resolutions appended as comments *after* dispatch only reach a re-plan because
  requeue now re-fetches comments (#837 fixed the stale-context bug that
  silently dropped them); if a ticket keeps bouncing on questions you already
  answered, suspect the worker never saw the answer — verify it's in the
  materialized context, don't just append again. When in doubt, fold the
  resolutions into the body and re-dispatch fresh. When folding resolutions into the body, the pre-flight resolutions HTML-comment marker `<!-- auto-dev-preflight-resolutions -->` moves with them — place it at the end of the body's resolutions section, exactly as it would end a marker-bearing comment. This keeps detection symmetric (marker-based) across both channels: the pipeline's Step 1b extraction (`auto-dev-plan.md`, #980) greps the body's resolutions section for the identical marker it greps comments for, and treats a marker-bearing body as the authoritative source when both channels carry it.
- **For migration-style tickets, give a deriving grep, not a hand-list.** When
  the change is "route all N call sites through helper X" / "rename every Y" /
  "add a field at every Z", do NOT enumerate the sites by hand in the
  resolution — hand-lists repeatedly miss sites (indirect assignments like
  `x.status = lookup[k]`, variants under a different variable name, sites added
  since you last looked), and each miss is another plan bounce. Instead give the
  worker the exact `grep -rEn '<pattern>' src/` that *derives* the full set,
  plus an explicit exclusion rule (e.g. "every match except `queue.py` — that's
  a different model") and a callout for any site the grep structurally cannot
  show. Make the acceptance criterion that same grep returning only the helper
  body. The inventory stays correct as the tree changes; your enumeration error
  stops being a failure mode.
- **Ground the sweep on `main`, not your worktree.** The worker gets a clean
  worktree off current `main`, so review `main` itself: ensure the dependency
  PRs are merged and `main` is fast-forwarded, then point the sweep at it. Tell
  the agent to ignore the orchestrator's own worktree being behind `main` —
  flagging that is noise (the worker never sees that checkout). Reviewing stale
  code, on the other hand, makes the agent miss real seams and the worker hit
  import errors the sweep should have caught.
- **The Plan Reviewer agent reads excerpts, not whole files** — give it the
  precise file list (and line ranges if known) so it lands on the real seams.

## Example

**Trigger:** "About to queue #461 (add last-tick + review-monitor + last-stage
to `cw status`). Harden it first."

**Sweep finds (abridged):** `last_tick` shape is unspecified (public --json
contract); the acceptance asks for PR "CI status" + "mergeable" but
`MonitoredPR` and the state file have neither field; the `last_stage`
placeholder text references a now-merged ticket and is stale; `_load_monitored_prs`
reads the wrong state key so the section is always empty.

**Triage:** resolve the placeholder wording, the empty-handling, and the
read-key bug (one-line, in-scope, makes the feature work) directly; escalate
two real forks to the operator — the `last_tick` JSON shape (per-client dict vs
single), and the missing CI/mergeable data (scope down to what exists vs extend
the producer in a future ticket).

**Output:** a `Pre-flight Resolutions` comment fixing the key bug, pinning the
per-client `TickSummary` Pydantic model, scoping the review-monitor section to
real fields, and correcting the placeholder — then "ready to dispatch."
