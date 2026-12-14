# RFC 0025 — One review engine skill for every harness

## Summary

A repository writes its review engine once, as a skill, and whichever harness the review lane uses runs it. A claude-native lane already does this: the review session reads the materialized `SKILL.md` and follows it. A codex lane will do the same in one `codex exec` turn: read the file, follow it, and let the skill write its own summary for cw to validate. The second description of the engine, `cw-engine.json`, and the role-turn, completion-checker and aggregator code behind it are deleted.

The engine-change park goes too. cw keeps reading the engine skill from the default branch, but no longer stops a branch that edits it: `review_engine_modified`, `cw review engine allow` and `guarded_paths` are removed. This rewrites the fourth acceptance line of #4326 to: default-branch materialization, summary validation and confirm routing are unchanged.

## Motivation

On a claude-native lane cw runs a repository's review skill as written, including its run plumbing, completion check and summary converter. On a codex lane cw cannot: it runs the engine only through `cw-engine.json`, up to eight role files and an aggregation prompt, each a separate turn, with a model writing the summary (#3216, RFC 0018 D-8). A repository that wants both lanes describes one review twice and keeps the two in step by hand. The second description is also weaker: the skill's own orchestration and deterministic checks do not run, every role runs every round, and the summary is model-authored (#4326).

The premise behind the split no longer holds. RFC 0017 rejected running the skill because "codex and opencode cannot run a skill". On codex-cli 0.177.1, one `codex exec` turn under the developer's own configuration ran a named scratch skill with arguments, read a file beside its `SKILL.md`, spawned a sub-agent and used the reply.

The codex path also costs code to keep: a manifest model and loader, a checker extraction and runner, an aggregator, doctor checks and their tests. cw calls out to a harness; the harness already knows how to follow a skill.

## Design

cw keeps what surrounds a round: the default-branch materialize, the args line, the preamble, summary validation, the convergence ledger, the fix loop, the confirm round and the attestation. The only new code is the codex turn, whose prompt is the engine preamble, an instruction to read and follow the materialized `SKILL.md`, the args line and any delta instructions. No skill discovery, symlink or harness-specific invocation syntax is needed.

This amends earlier records. RFC 0018 D-8 (codex runs the engine from a manifest) is reversed. RFC 0017 D-13 (a branch that edits its engine parks) is withdrawn; D-2 (the engine is read from the default branch) stands. RFC 0017's rejected-approach statement that codex cannot run a skill, and RFC 0019's statement that only claude-native has skills and subagents, are out of date for codex. ADR-0024 keeps the default branch as the engine's source and loses the engine guard set.

### Epic I — One engine skill on both lanes

A codex review lane runs the repository's review skill itself, in one turn, and validates the summary the skill writes. The manifest path is deleted after a real engine has completed a round that way.

### Epic II — Remove the engine-change park

A branch that edits its review skill is reviewed by the default-branch copy and is not parked. The park, its release command, its configuration key and the code that only served them are deleted.

## Phasing

| Wave | Sprint | Ticket |
|------|--------|--------|
| 0 | 1 | B1 — delete the engine-change park |
| 1 | 1 | A1 — one-turn codex engine round |
| 2 | 2 | A2 — delete the manifest path |

B1 goes first so A1 is written against a codex round without a preflight step. A1 also waits for #4253 (RFC 0024 S2), which stops cw passing `--sandbox` to codex.

## Resolved decisions

- **D-1 — One engine skill, run by the lane's harness.** A repository has one review engine skill. A codex lane runs one turn that reads the materialized `SKILL.md` and follows it; the skill writes its own summary and cw validates it. Reason: write and maintain less code, and reuse what harnesses already do.

- **D-2 — The manifest path is retired.** `cw-engine.json` and the role-turn, completion-checker and aggregator machinery are deleted. Deletion waits until a real review engine has run end to end on codex.

- **D-3 — The engine is still materialized from the default branch.** Both lanes read the skill directory from the default branch through a git object read.

- **D-4 — There is no engine-change park.** `review_engine_modified`, `cw review engine allow`, `guarded_paths` and the preflight that only served them are deleted. This rewrites acceptance line 4 of #4326.

- **D-5 — Skill-development risk belongs to the repository.** A risk that only arises when a repository develops its own review skill, or develops cw itself, is solved in that repository (its own skill reviewer, `review-extras.md`), never with cw product code.

- **D-6 — Claude-native and codex run engines.** Opencode stays refused by its harness capability. There is no per-engine supported-harness setting.

- **D-7 — The engine turn uses the developer's harness configuration.** cw adds no new sandbox, lean profile, anti-forgery check or guard around it. The existing read-only guard stays as it is. The one-turn round lands after #4253.

## Tickets

### B1 — Delete the engine-change park

- **Epic:** II
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** A branch that touches the engine skill or a `guarded_paths` entry parks as `review_engine_modified` until `cw review engine allow` names its head, on both lanes. The park, the release command and the config key are removed; the default-branch materialize stays. Do not dispatch until #4328 has merged, because this repository's own skill reviewer must exist before the park goes.
- **Scope:** D-3, D-4, D-5
- **Acceptance:**
  - On both lanes, a branch that edits the engine skill or a file it reads is reviewed by the default-branch skill and does not park.
  - `cw review engine preflight`, `cw review engine allow`, their modules, the guard-set code in `review_engine/skill.py`, the blocker reason, disposition, park guidance, event type and dev-queue row field are deleted.
  - The preflight step, the park-release paragraph and every `review_engine_modified` row are removed from `.claude/commands/` and the cw-orchestration skill in the same PR.
  - `guarded_paths` is removed from `ReviewEngineConfig`, the context stamp and the scope-grant fingerprint; a `clients.yaml` that still sets it fails to load with an error naming the key, with no compatibility shim.
  - A row parked `review_engine_modified` before the upgrade is released by a plain `cw dev-queue requeue`, and state files and event logs written before the upgrade still load.
  - `config/CONFIG_REFERENCE.md`, `docs/events.md`, `docs/dispatch-runbook.md`, `docs/headless-contract.md` sections 12.11 and 12.13, ADR-0024 and `ARCHITECTURE.md` no longer describe an engine guard, and RFC 0017 D-13 carries an amendment note.
  - All repo quality gates pass with coverage floors unchanged.

### A1 — One-turn codex engine round

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** B1
- **Context:** A codex lane refuses a skill without `cw-engine.json`. This ticket runs such a skill in one codex turn, leaving the manifest path in place for skills that have one. Starts after #4253 has merged.
- **Scope:** D-1, D-3, D-6, D-7
- **Acceptance:**
  - On a codex lane, a skill with no `cw-engine.json` runs one codex turn prompted with `ENGINE_PREAMBLE`, an instruction to read the materialized `SKILL.md` and follow it, the unedited args line and any delta instructions.
  - The skill writes the summary at `summary_path`, and cw validates it with the checks `cw review engine record` applies; cw authors no summary field.
  - The turn's argv carries no `--sandbox`, `--ignore-user-config`, `--disable`, `--output-schema`, MCP override or project-doc override; the lane's model and reasoning-effort pins and `approval_policy=never` stay.
  - The turn runs under the existing read-only guard, as the aggregation turn does today, and is classified in `tests/test_read_only_guard_sites.py`; no other guard is added.
  - A failed turn blocks as `engine_turn_failed` with the codex failure reason, and a missing summary blocks as `engine_no_summary`; retry eligibility follows the claude-native mapping for a missing summary and the existing transient set for a failed turn, documented in contract section 12.12.
  - A single-file `.claude/commands/<name>.md` engine runs on a codex lane the same way.
  - The codex capability declaration says `skills` and `subagents`, the review profile does not report the user config as ignored for an engine turn, and `cw doctor` stops warning about a codex lane whose skill has no manifest.
  - A skill with a `cw-engine.json` behaves as before, and an opencode lane is still refused as `review_engine_unsupported_backend`.
  - Hermetic tests with a fake codex runner cover pass, fail, delta round, missing summary and failed turn, and all repo quality gates pass with coverage floors unchanged.

### A2 — Delete the codex manifest path

- **Epic:** I
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** A1
- **Context:** The operator's real review engine lives in a repository cw's workers cannot read, so the operator runs it on a build containing A1 (removing `cw-engine.json` from that repository's default branch first) and records the result here before this ticket is dispatched. #3964 is moot once the completion checker is gone.
- **Scope:** D-1, D-2, D-6
- **Acceptance:**
  - This ticket carries the operator's record of a real engine completing a codex round through A1 (date, cw version, codex version, verdict, coverage; no repository names or finding text); without that record the ticket blocks and nothing is deleted.
  - The manifest model and loader, `validate --kind manifest`, the manifest schema export, the completion checker, the role turns, the aggregator, their preambles, manifest refusal causes and friction kinds are deleted with their tests.
  - `cw doctor` keeps the runtime-capability check for engines and drops the manifest and completion-checker checks.
  - Every codex engine round takes the one-turn path, and a leftover `cw-engine.json` is ignored.
  - `docs/headless-contract.md` sections 12.10, 12.12, 12.13 and 12.14 and `config/CONFIG_REFERENCE.md` describe one engine contract for both lanes, and RFC 0018 D-8, RFC 0017's rejected-approach line and RFC 0019's capability statement carry amendment notes.
  - All repo quality gates pass with coverage floors unchanged.

## References

- `src/cw/codex_review/_engine_round.py:524` — `run_engine_pass`, the codex round: preflight (`:267`), materialize and manifest load (`:291`), role turns (`:391`), aggregation (`:418`).
- `src/cw/codex_review/_engine_start.py:37` — `engine_round_spec`, which refuses a skill with no manifest.
- `src/cw/codex_review/_engine_aggregate.py:145` — the aggregator turn A1's turn replaces.
- `src/cw/codex_review/_engine_completion.py:74` — the completion checker A2 deletes.
- `src/cw/review_engine/materialize.py:172` — `materialize_skill`, already called by both lanes.
- `src/cw/review_engine/skill.py:31` — `SKILL_LAYOUTS`; `guard_patterns` at `:189` serves only the park.
- `src/cw/review_engine/validate.py:67` — `engine_precheck`, the head and clean-tree check that stays.
- `src/cw/review_engine/preflight.py:67` — `run_preflight`, the park B1 deletes.
- `src/cw/cli/review/engine.py:218` — `preflight`; `allow` is at `:399`.
- `src/cw/models/client.py:328` — `guarded_paths`; `ReviewEngineConfig` forbids unknown keys.
- `src/cw/scope_grants.py:163` — the fingerprint that includes `guarded_paths`.
- `src/cw/codex_review/_roles.py:168` — `_build_generic_codex_argv`, which takes `lean_profile` and requires a schema path today.
- `src/cw/codex_review/_const.py:122` — the lean profile's disabled features, `multi_agent` and `plugins` among them.
- `src/cw/executor/_capabilities.py:63` — codex declares `skills=False, subagents=False`.
- `tests/test_read_only_guard_sites.py:35` — every codex launch site must be classified.
- `.claude/commands/auto-dev-review.md:283` — the claude-native turn: read `SKILL.md` and follow it.
- `docs/headless-contract.md:1560` — section 12.10, the engine-skill contract.
- `docs/rfcs/0017-repo-review-engine.md:244` — the rejected approach that assumed codex cannot run a skill.
- `docs/rfcs/0018-backend-stage-parity.md:75` — D-8, reversed here.
- `ARCHITECTURE.md:302` — reads that judge a branch stay on the default branch.

## Handoff Brief

**Authored:** 2026-12-14 at 967d72c69
**Exit:** 1 sprint block

### Decisions

- **D-1 to D-7** live in `## Resolved decisions`, which is the single source. All are operator-settled.

### Rejected approaches

- **Keeping `cw-engine.json` as a fallback.** Two descriptions of one review and two code paths, with the attestation left to tell them apart.
- **Invoking the skill by name (`$name`).** Codex does not scan `.claude/skills`, so it needs a `.agents/skills` link, and native discovery loads the branch's copy, not the default branch's (D-3).
- **cw writing the summary from the turn's final message.** A second summary path, and the skill's own derivation would not count.
- **A per-engine supported-harness setting.** A field to keep accurate; harness capability already refuses opencode (D-6).
- **A writable round directory or a narrow sandbox for the turn.** The developer's codex configuration decides (D-7).

### Evidence

- See `## References`. Codex facts, codex-cli 0.177.1: skills are discovered in the repository's `.codex/skills` and `.agents/skills` and in the user's `~/.agents/skills`, not in `.claude/skills`; a live turn ran a skill with arguments, read a sibling file and spawned a sub-agent.
- Not established: a skill writing its summary under a writable sandbox, named agent types from `.claude/agents` on codex, and any real review engine on codex. A2's gate covers the last.

### Do not re-adjudicate

- **Files outside the skill directory** run as the branch has them once `guarded_paths` is gone. That is D-4 and D-5.
- **A Claude-only skill on a codex lane** fails at summary validation rather than being refused up front. Acceptance line 3 of #4326 is met by harness capability only (D-6).
- **A read-only codex configuration** leaves the skill unable to write its summary and blocks as `engine_no_summary`. cw does not override the sandbox (D-7).
- **Unchanged:** the summary schema, the built-in reviewer roster, the confirm round, opencode's refusal and the read-only guard.

### Orchestrator brief

- **Drives:** `sprint-buildout` on this RFC; dispatch B1, then A1 once #4253 is merged; hold A2 until the operator's end-to-end record is on the ticket.
- **Terminal state:** all three tickets shipped, #4326 closed by this milestone, #3964 closed as moot.

## Issues

Issues: [milestone 30](https://github.com/mattwwarren/claude-workspace/milestone/30), epics #4329 and #4330, tickets #4331 (B1), #4332 (A1) and #4333 (A2).
