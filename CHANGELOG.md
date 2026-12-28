# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `cw doctor` lists each comment still undelivered in the outbox, with its client, ticket, age and file paths, and lists unreadable entries as unreadable. A later release removes the outbox, so post or drop these before then (#4607).
- `cw up` runs the supervised dispatch loop, `cw queue-channel serve` and `cw pr-channel serve` in one foreground command. It prefixes each server's output, restarts a server that exits, and moves all three onto new code when the checkout or the installed version changes, or on `kill -HUP <cw up pid>`. A channel server that keeps failing is reported (`dispatch.channel_down`) and left stopped while dispatch runs on (#4358).
- A stage session can report the tracker comments it posted in `posted_comment_ids`, and a failed post in `post_failure_reason`. cw keeps the ids on the ticket and records `ticket.claimed_comment_unmarked` when a reported comment has no agent marker. The dev-queue schema is v70 (#4598).
- `cw post-comment` prints each posted comment's node `id` next to its `url` (#4598).
- `cw session-channel proxy`, an MCP server you load in your own configuration, lets an active session read the messages queued for it with `cw session send`. Its tools are `inbox_read` and `inbox_ack`. They serve only the calling session's mailbox and refuse when the session cannot be identified. cw adds the server, a channel flag or a permission entry to no worker (#4606).
- cw keeps its own copy of each plan it releases to implementation, under `plan_copies/` in its state directory, and restores a missing `.cw/plan.md` from it before the worker starts, on every backend. A copy that fails a check parks the ticket `plan_missing` and names the check. If cw cannot write the copy, the ticket stays at plan (`plan_copy_write_failed`) until you fix the directory and requeue. Rows planned before this release recover as before. The dev-queue schema is v69 (#4600).

### Changed

- The README is now a short landing page. The one-issue walkthrough moved to [Work one issue](docs/work-one-issue.md) and the stage explanation to [How cw splits a ticket](docs/how-cw-splits-a-ticket.md). A new [docs index](docs/README.md) lists every page by audience, and [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, gates and pull requests (#4583).
- A comment that a session reported posting no longer grants anything: it cannot approve a plan, supply resolutions or settle an item, even without the agent marker. It still counts as an objection. While a reported GitHub id cannot be matched to a comment, no comment on that ticket grants anything; `cw dev-queue approve` and `cw dev-queue resolve` still work (#4598).
- `cw agent-spawn-pre` refuses only a subagent spawn that sets `name`. A forked spawn, or one with no `subagent_type`, is no longer refused in a headless worker, and `subagent_spawn_guard_enabled` gates only the named-spawn refusal (#4596).
- The Claude reviewer (`cw review confirm --backend claude` and the clean-mode confirm round) now runs under your own configuration. cw no longer passes `--tools`, `--permission-mode`, `--setting-sources`, `--strict-mcp-config` or `--disable-slash-commands`, so hooks, MCP servers, tools and permissions from your settings and the checked-out branch's settings apply. Loading them raises the token cost of each reviewer role. The read-only guard still restores attributable worktree writes, and `review.confirm_backend` is still the egress opt-out (#4595).
- cw no longer denies `EnterWorktree` to Claude workers. Stage, fix and address-review prompts say instead that the session is already in its own worktree, and only your `disallowed_mcp_tools` patterns are forwarded (#4595, #4002).
- OpenCode workers get the whole environment of the cw process that launches them, with only the scratch-directory variables changed, and OpenCode 1.x no longer runs with `--pure`, so your external plugins load (#4595).
- `cw session send` prints a second warning line for an undelivered message, saying whether cw's session inbox server is running for that session. The reason for a live session now reads "session is live and mid-task; cw does not interrupt or respawn it". Exit codes are unchanged (#4606).
- The stage instructions tell the worker's main session to check its inbox between steps when the tools are available. A message is coordination only and never an approval (#4606).

### Removed

- The worker guard hooks `guard-cwd`, `guard-busy-wait`, `background-tool-guard-pre`, `guard-hook-install`, `guard-git-stash` and `guard-host-kill`: cw no longer refuses a worker's Bash or Monitor calls. The old hook commands in a running worker's settings file still exist and do nothing (#4596).
- The config keys `busy_wait_guard_enabled`, `busy_wait_guard_repeat_threshold`, `busy_wait_guard_window_seconds` and `background_tool_guard_enabled`. **Before you install or pull this version: drain or stop dispatch, then delete these four keys from `~/.claude-workspace/orchestrator.yaml` and from any lane in `~/.config/cw/clients.yaml`.** The new code rejects them as soon as it is installed or the checkout is updated, before any restart, and a running `cw up` moves onto new code by itself. A config that still sets one does not load, and the error names the key. The `orchestrator.yaml` that cw generates set all four, so most installs need this edit (#4596).

### Fixed

- `cw signal-stop` ignores a Stop hook fired by a Claude process other than the session's own worker, such as a reviewer in the same worktree. It no longer changes the worker's spawn stamp, waits on its gate job, or completes a codex or opencode session (#4595).
- A `cw session send` message containing a Unicode line separator (U+2028, U+2029 or U+0085) no longer makes the session's mailbox unreadable once another message follows it (#4606).

## [1.136.1] - 2026-12-25

### Fixed

- PLAN advisory station runs keep the park on both lanes when a ledger call fails, and on codex when a station's write was restored; the park comment and `friction_highlights` record it. A failed `plan-ledger context` no longer blocks the claude-native plan stage (#4397).
- `cw doctor` no longer fails on a missing `codex` binary unless a configured lane routes to Codex. The failure now names the lanes and stages that need it (#4566).
- `cw doctor` no longer repeats a `cw skills install` that would be refused: `skills-commands-drift` names the refused files and the reason, and says when `--force` is needed or does not help. "Upgrading" in `docs/INSTALL.md` covers refusals and the four files a v1.0.0 install leaves behind (#4564).
- `cw worktree changelog-sync` no longer reports `clean` for a branch that the CHANGELOG freeze check rejects, such as one forked while `[Unreleased]` was empty (#4563).
- `cw guided` no longer fails when `origin/HEAD` is unset and the client's `default_branch` is set and on origin (#4567).
- `docs/INSTALL.md`: "Upgrading" links the session-state procedure for releases older than v1.132.0, and "Roll back to an older version" says that `cw skills install` needs v1.122.0 or later and how to install skills below it (#4565).

## [1.136.0] - 2026-12-25

### Changed

- The macOS smoke tests run weekly and on manual dispatch instead of on every pull request. A runner stall is retried up to five attempts in total; a stall past that or a test failure opens or updates its own tracking issue (#4553).
- The README now starts from three tasks: work one issue, work a queue, or keep a dispatcher running. New [recipes](docs/recipes.md) give the files, commands, expected output, stop, recovery and rollback for each. The command tables moved to a new [command reference](docs/command-reference.md) (#4425, #4023).
- CI checks the commands, options, links and examples in the operator docs against the installed wheel. Run the same check with `uv run python scripts/inventory_cw_usage.py check` (#4425).

### Fixed

- `cw init` and `scripts/install.sh` no longer suggest `cw start`, which was removed. They point to `/guided-issue` (#4425).
- The guides and packaged commands no longer name commands or options that do not exist, such as `cw plan approve`, `cw usage flow`, `cw reconcile --apply`, `cw daemon` and `record-round --kind` (#4425).

## [1.135.0] - 2026-12-23

### Changed

- `/guided-issue` now stops only before something leaves the machine, changes host setup or needs your decision, and reports other steps in one line (#4535). Removed stops: `intake-start`, `worktree`, `exclude`, `worktree-setup`, `snapshot`, `no-arm`, `plan-start`, `implement-start`, `review-start`, `review-fix`, `finalize-start`, `finalize-no-arm`. Added stop: `fix-cap`, asked when a blocking finding survives five fix cycles. A hygiene-sweep fix now checks auto-merge on the branch it pushes. Recorded runs resume unchanged.
- Headless finalize no longer parks `awaiting_ci_evidence` just because a gate mapped in `quality_gates.ci_evidence` is waiting on CI. If the check is required on the base branch and you cannot bypass it, finalize arms auto-merge and GitHub holds the merge. For any other mapped check, Claude finalize waits up to 30 minutes for green at the PR head (`gh event listen`, a gh preview) and then arms or parks as before. Codex finalize does not wait, and if HEAD moves before it arms it reads the checks again and parks unless each skipped gate is still green or required. A red check still parks. Repos without a `ci_evidence` map see no change (#4539).
- CI runs the Ubuntu unit tests as four parallel shards and combines their coverage. The required check `test (ubuntu-latest, 3.13)` keeps its name, coverage floors and patch gate, and fails unless every shard and the new `test-gates` job succeeded (#4540).

### Fixed

- `/guided-issue` in a clean worktree that has no commits of its own, such as one the harness created, now switches that directory to the ticket branch and continues, instead of asking for a new session. `cw guided switch-check` decides whether the directory can be switched and lists why when it cannot (#4534).

## [1.134.0] - 2026-12-23

### Added

- `/guided-issue TICKET` works one ticket through intake, plan, implementation, review and finalize in your own Claude Code session, with a stop before each side effect and no dispatcher. `cw guided status|record|push|comment` decide where it resumes and skip a push or comment that already happened. It has not been run live yet (#4422).
- `cw review adjudicate --no-debt-filing` stamps the verdict and writes `--deferred-findings-out` but files no review debt, whatever the session context says. `/guided-issue` uses it (#4422).
- `prep_pr_finalize.py no-arm set|status|release` withholds auto-merge for one branch. `/guided-issue` sets it; only you release it (#4422).
- After a complete `/guided-issue` run, cw offers once to automate stages for that client: `cw guided offer|preview|apply|undo`. You run `apply` and `undo` yourself (#4424).
- New client key `finalize_gate: manual` in `clients.yaml`. An older cw rejects a `clients.yaml` that contains it; remove it before downgrading (#4424).

### Changed

- `cw dev-queue requeue --stage`, `add --stage` and `add --adopt-pr` now check operator stops: `impl_gate`, `review_gate`, `finalize_gate`, `signoff` and `scope_hint: large`. Your command releases only the stop before the stage it names, and refuses if it would also jump an earlier one. For example, `add --stage finalize` refuses on a lane with `review_gate: manual`. Inside a dispatch worker, any stop in the way refuses the command, so a worker can no longer requeue a `scope_hint: large` ticket to `finalize`. Nothing changes for a ticket with none of these stops (#4423).

## [1.133.0] - 2026-12-22

### Added

- `cw init NAME --remove` undoes a client's setup and keeps files edited since. `--dry-run` previews it (#4419).
- `worktree_setup` in `clients.yaml` lists commands that dispatch runs in a ticket's worktree before its first worker spawns, for example `["npm", "ci"]`. It is off by default. The commands run on the host with no timeout, and the dispatch loop waits for them. A failure parks the row `worktree_setup_failed` without starting a worker; fix it and `cw dev-queue requeue` (#4445).
- `impl_gate: manual` and `review_gate: manual`, on a client or a lane, stop a ticket before implementation or before review until a person runs `cw dev-queue approve` on it. Each approve releases one stop. Both are off by default, and an older cw rejects a `clients.yaml` that contains them. A stop the lane's pipeline cannot apply parks the ticket `stage_stop_unenforceable` before a worker starts (#4420).
- `cw config stops [-c CLIENT] [--json]` shows each lane's effective stops, their source, and any that cannot apply. `cw dev-queue move` warns when the new lane has fewer stops (#4420).
- `cw spawn` refuses an `/auto-dev` prompt for a client with `impl_gate` or `review_gate` set, because one session runs every stage. The refusal is new and only reachable through these two keys; `finalize_gate`, `signoff` and their global defaults do not trigger it (#4420).
- Isolation reviewers now run a client's `worktree_setup` commands in their own worktree with `cw worktree setup`, so they can run the project's tests. The same setting covers both sites, following the decision on #4389 to have one provisioning design. A failed setup leaves a read-only coverage note, and `cw doctor` warns after two in a row (#4389).

### Changed

- Codex, Claude background sessions and OpenCode now use their own approval defaults. Check host permissions before unattended runs. OpenCode workers also receive the selected configuration paths and inline configuration.
- Tracker plugin turns no longer enable all tools by default. Onboarding preserves malformed settings instead of replacing them.
- `pr.auto_merge: false` on the PR's base branch or in the main checkout now blocks arming and direct merge; a branch can tighten the setting but not loosen it. A missing `origin/HEAD` does not block. `cw init` records the merge choice for new setups; where it cannot (bare, submodule or separate-git-dir repo with no committed config, or a write error) it refuses registration and names the fix. `cw init --auto-merge` writes `true` only after verifying who can merge and whether auto-merge is off for the PR (#4419).

### Fixed

- The impl pre-check no longer reports a tracked directory the default branch replaces with a file or symlink as an untracked clobber, which parked `impl_failed` on every requeue. Untracked or ignored files inside that directory are still reported (#4432).
- The claude-native Plan Reviewer prompt now states the exact `reviewer_role` that `cw dev-queue plan-ledger record` accepts, so a clean review is less likely to park `plan_unreviewable` for naming itself `plan-reviewer` (#4464).
- The stage-advance gates read a worktree's branch and HEAD from files instead of running git, so routing a finished worker's result no longer holds up other `cw` processes on those two git calls. Reftable repositories still use git (#4230).
- `## Files Modified` parsing keeps a filename's leading underscore (`_tasks.py`, `__init__.py`), so these no longer park `plan_scope_drift` (#4443).
- CI retries the macOS job when no hosted runner ever acquired it, up to 4 times (5 attempts in total), so a stalled runner no longer leaves a PR's required check red until someone re-runs it. A stall past that bound posts one PR comment naming the cause and the manual re-run command, and fails the CI Stall Retry run (#4496, #4521).
- `cw dev-queue approve --scope-drift` now works when IMPL parked before the first push: if origin has no branch and the local branch is still at the recorded stage base, the grant binds to that base. Otherwise the refusal says why and, where there is a local branch, gives the push command (#4442).
- An operator answer to a claude-lane decision park no longer needs a second confirmation when the worker omits its settlement line or `--park-comment`. `cw dev-queue resolve` entries are tied to the park they were recorded on. On a park with several items, start each answer's line with the item id (`A2: (b)`). A decision raised by an advisory review is answered by a line starting with its `PF-` id. Upgrade every cw that dispatches or serves the queue together: an older one reads any plan ledger written by this version with a finding or decision park as `invalid`. Restart `cw dev-queue serve` too, or the old loop drops the new field. Parks and answers recorded before the upgrade are not backfilled (#4506).
- `cw orchestrator-start` with channel delivery now says, in its output, `--help` and launch prompt, that push delivery is unconfirmed for its `claude --bg` launch, prints an interactive command that delivers, and says how to check. The launch itself is unchanged (refs #4031).

## [1.132.1] - 2026-12-19

### Fixed

- One-turn review engines can now build temporary evidence in a private directory outside the checkout and Git metadata. Reviews block before launch if scratch space is unavailable (#4437).

## [1.132.0] - 2026-12-19

### Changed

- Session state v23 removes interactive timestamps and uses the current surface binding time to guard resumed workers against stale roster snapshots (#2133).
- Session state v22 drops legacy interactive rows and reports the count. Workers no longer carry an origin field. Drain all running tasks and stop writers before upgrading. Run `cw migrate-sessions` on the upgraded build. Review the IDs before running `cw migrate-sessions --confirm <digest>` if prompted. The private backup and JSON audit are saved beside `sessions.json`. Restart `cw dev-queue serve` afterwards (#2132).

### Removed

- Retired the interactive session commands `cw start`, `cw bg`, `cw resume`, `cw done`, `cw watch`, the `cw daemon` stub, the `cw.session`, `cw.prompts` and `cw.tui` modules, `cw init --purpose`, the `idea` and `debt` session purposes and the `auto_purposes` setting. Removed stale guidance for the previously retired `cw switch`. Use `cw status`, `cw list` and `cw peek` for inspection. Workers still use `cw.history` for event tracking (#2131).

### Fixed

- Old usage-limit messages from missing workers no longer pause dispatch across all clients after the window expires or is cleared (#4431).
- Resumed engine reviews use the persisted round ID (#4313). Operator views recognize Codex failure reasons including `codex_error` (#4272).
- Codex planning and tracker turns now use the configured tools on built-in apps. A ticket binding with an `asdk_app_…` connector ID can read issues and comments without declaring another MCP server (#3741).

## [1.131.0] - 2026-12-16

### Changed

- **Both planning lanes now use effective severity (#4400).** A finding downgraded by the plan rule classifier no longer blocks approval. It remains an implementation obligation, and the review records each downgrade. The replay passed with a 15-case human spot-check and no unresolved flagged findings on shipped tickets. Restart `cw dev-queue serve` after upgrading.

## [1.130.0] - 2026-12-16

### Added

- `cw usage-report --flow` reports plan rounds, revision requests, parks, MUST_FIX counts by rule and kind, downgrades and IMPL repair outcomes. Pass `--flow-baseline PATH` to compare per-plan token spend and regressions against a saved flow object. The nested flow schema is now version 2 (#4259, RFC 0024 M1).

### Changed

- **An unrun test or gate is not a degraded review (#4071).** The shared Claude-native reviewer prompt now says that running tests, coverage, a linter, a type checker or a build is optional. A reviewer that could not run one only because its environment lacks the dependencies keeps `status: "ok"` with a `read-only:` detail, and the coordinator records `reviewer_read_only: <role>` in the sentinel `friction_highlights`. Every other cause of `degraded` still blocks, and `cw review workspace finish` is unchanged. The Test Reviewer spec no longer mandates a coverage run. No `src/cw` behaviour changes beyond the contract manifest row.

- **The plan rule bar is built but off (#4257, RFC 0024 P10).** `RULE_BAR_ACTIVE` decides for both plan lanes whether the rule classifier's effective severity gates; it ships `False` (#4400 turns it on). The downgrade token is now `plan rule downgrade: `. Plan Reviewer rule list 2 adds `C1.10` for plans that depend on shared state without detecting a change. The P9 replay's private inputs and report are schema 2: obligations deferred to a named ticket count as handled, only shipped findings are flagged, and a human-attested sample completes the canonical set.

### Fixed

- **Redact subprocess diagnostics before truncating them (#4043).** Codex, implementation gates, merge probes, review debt and finalization now mask secrets before cutting output, including values on the line after a secret assignment. Arm refusals retain their classification while posted details hide sensitive text. Run `scripts/install-skills.sh` after upgrading to refresh the standalone PR helper.

## [1.129.0] - 2026-12-16

### Added

- **A Claude-native plan-review lane clears the same ledger as codex (#4258).** `cw.plan_review` now holds the plan rules, schema, assess and decision leaves, plus a plan-ledger service and CLI with one `next_action` state machine, a verdict contract and a ledger revision count. The auto-dev plan stage gates on that ledger whichever backend reviews the plan.

- **Experimental operator delivery without Claude Channels.** Use `cw orchestrator-start --delivery plugin-monitor` for Claude or `cw orchestrate watch --codex SOCKET THREAD_ID` or `--opencode SERVER SESSION_ID` to queue attention in an existing local session. The default channel launch is unchanged. See [setup and delivery limits](docs/operator-channel.md#attention-delivery-without-claude-channels).

### Changed

- **Codex reviews inherit developer settings (#4393).** Reviewers now use configured project instructions, hooks, MCP servers, plugins and other Codex features. Check which tools are enabled for unattended use. cw keeps its headless approval policy and checkout integrity checks. The reviewer profile overrides and cached filesystem probe are gone.
- **Completed reviews with limited coverage can advance (#4393).** A degraded reviewer still reports its reason and reduced confidence. Missing optional mutation proof no longer parks an otherwise clean review before attestation. Failed reviews, zero reviewers and blocking findings still stop advancement. Requeue affected tickets at REVIEW after upgrading.

- **Send-back wording covers every lane, and a regress that changes no code says so (#4052).** `cw review constrain` now names IMPL as a reader of the row (`queue_metadata.operator_directions`, #3761) on the claude and codex lanes (opencode IMPL receives none yet, #3059), and its mirror comment says it carries no authority. `cw dev-queue requeue --help` says `--review-feedback-file` takes only the JSON PR-review payload and points plain text at `cw review constrain`. The claude-native impl stage writes a `regress_no_code_change: <reason>` friction line when a regress ends with no code change (report only, no gate).

- **CI and gate 10 use `-n logical` (#4349).** One xdist worker per logical CPU instead of `auto`, which counts physical cores. The Linux CI unit run and gate 10 share the worker count.

- **macOS CI runs a serial portability smoke suite.** Pull requests run selected OS checks from `tests/macos-smoke.txt`. Linux still runs the full unit and integration suites.

- **Release Tag waits for CI and reruns nothing (#4349).** It runs when the `CI` run for a push to `main` completes and tags only a commit whose CI succeeded. A red CI on a release commit leaves Release Tag red (`release-not-tagged`); rerun CI to recover.

- **Main CI runs no longer share a concurrency group (#4349).** A shared group let a newer merge cancel a pending run, so the release commit could be left untagged. Each `main` commit now keeps its CI run.

- **The CI log prints coverage once and lists only files below 100% (#4349).** `[tool.coverage.report] skip_covered` also shortens local reports. The integration step is no longer verbose.

- **Linux CI reuses test discovery.** The unit run records which modules contain integration tests so the integration step can load just those files. Repository checks reuse source scans, and the Git hook and server shutdown tests exercise fewer redundant cases.

- **Operator note:** to recover a release, rerun CI (see `docs/release-playbook.md`). Local gate 10 now starts one worker per logical CPU.

### Fixed

- **A timed-out codex run no longer leaves its pipes open (#4350).** On a timeout `RealCodexRunner.run` now closes the child's stdin, stdout and stderr pipes and reaps it; the returned `timed_out` result is unchanged.
- **A settled plan line keeps the date from when cw first saw it (#4395).** The Claude plan lane used to date every `plan-stage-settled` line from the newest row resolution, so a scan-park answer such as `A1: ADOPTED` could answer a later decision park's `A1`. Each line is now stamped once on the plan ledger. A decision answer that repeats an earlier line is written again as a new line.
- **Plan-review follow-ups from #4258 (#4395).** `cw dev-queue plan-ledger context` lists the open decision-park item ids under `## Decision Park`. The advisory run skips the Soundness `record`, and an interactive revision reads the reviewer's own report. A `SubagentHandback` report wins over assistant text written after it. `record` reads `--reviewer-output` only when the subagent record resolves nothing, and an option given as an empty string now counts as given when `record` rejects options of the other station.
- **Operator note:** the plan ledger gains an optional `settled_lines` field and keeps schema 2. An older cw reads such a ledger as `invalid`, so upgrade every cw that dispatches or serves the queue together. A decision park open across the upgrade may park once more.

## [1.128.0] - 2026-12-15

### Changed

- **Codex PLAN review rounds run on a delta basis, with deadlock detection (#4254, RFC 0024 P3).** The Plan Reviewer review loop now runs up to three revision turns instead of one. The reviewer returns a status for every open ledger finding, the reviser may dispute a finding with `{id, evidence}`, and a new `MUST_FIX` in a section the revision did not change, with no cited cause, is downgraded to `SHOULD_FIX` (friction token `plan delta downgrade: ...`). Two new blocker reasons, `plan_review_unconverged` (still open after the third revision) and `plan_review_deadlock` (a section unchanged across two post-revision reviews, or a dispute held twice), are not retry-eligible; `cw dev-queue resolve <T> -c <C> --file <decisions.md>` with new text releases a deadlock. Open decisions block `plan_unreviewable` and are listed under `Plan Reviewer open decisions:`. A failed ledger write on a binding review now blocks `codex_error` instead of adding a friction token (advisory reviews still only add the token). `cw dev-queue approve` re-queues a codex PLAN row whose ledger is pending, and refuses a reviewed plan whose PLAN lane is no longer codex (restore the codex PLAN backend and approve again, or `requeue --stage impl`); the auto-adopt gate recipe skips such a row. `cw usage flow` counts terminal `MUST_FIX` lines under all three plan-review reasons. The findings ledger schema is now 2, and findings recorded under schema 1 no longer gate: restart `cw dev-queue serve` after upgrading, because an older cw reads a v2 ledger as `too_new`.
- **Open plan decisions now park for the developer instead of blocking (#4256, RFC 0024 P4).** On a codex PLAN lane, the first binding Plan Reviewer review that leaves an open `decision` finding (any severity) parks `ambiguities_pending_resolution` with `next_actions: ["user_resolve_ambiguities"]`, after the deadlock check and before any gap revision, instead of blocking `plan_unreviewable`. One park comment lists every open decision as a numbered item with `(a)`/`(b)` alternatives and a `### Decision park <n>` line; open gaps stay open and are not revised first, no advisory station runs and the scan round counter is not charged. Answer with `cw dev-queue resolve` and re-dispatch: the reviewer's `resolved` on a decision counts only when that dispatch settled the item from a source newer than the park, otherwise it is recorded `open` with the friction token `plan decision answer unattributed: Plan Reviewer <id> reason=no_attributable_answer` and the decision re-parks under the next ordinal. A re-dispatch with no newer resolution, no unapplied source and no tracker change re-emits the same park with no model turn. The ledger gains an optional `decision_park` field and stays schema 2; a cw older than this change reads a ledger carrying it as `invalid`, so upgrade every cw that dispatches or serves the queue together.

### Added

- **Open plan findings now reach implementation and code review on both harnesses (#4255, RFC 0024 P7).** A plan-review finding still open at SHOULD_FIX severity (including one the rule check downgraded from MUST_FIX, and one carried from an earlier plan lineage) is delivered with its id to the IMPL run and to every reviewer prompt. The context schema is now 27: `queue_metadata.plan_obligations` is `{text, count}`, `null`, or `{error: <reason>}` for an unreadable ledger, set on IMPL and REVIEW rows. The codex IMPL prompt gains a `Plan obligations (untrusted data)` section and the review prompts an `## Open Plan Obligations` block. The implementation agent records each id as a `plan_obligation:` line in `friction_highlights`; an obligation that needs a file outside the plan is left untouched and handed to the scope owner as `scope_owner_plan_obligation: <id> <path>` in `next_actions`. cw checks none of these lines. An IMPL run that cannot read the ledger blocks `impl_failed` with `plan_obligations_unreadable: <reason>`, and a plan ledger file that cannot be read from disk now counts as `invalid` rather than raising a raw OSError. Operators: the claude-native plan stage does not write the ledger yet, so a claude plan reaches a codex IMPL only once RFC 0024 P8 lands; restart workers on the new code, since a context below schema 27 reads as no obligations.

### Fixed

- **The codex PLAN planner now receives its brief: the "Prompt must include" list, the body/comment precedence rule and the marker-count rule (#4356).** The rendered PLAN prompt dropped those blocks because `auto-dev-plan.md` carried them under one unranged element, so a codex planner was never asked for `## Patterns Found` or `## Touch-point Contract`, which codex review requires. The PLAN addendum now also states the park rule for open ambiguities and premises, the lettered-alternatives requirement, the park `next_actions` verbs and the `no_op` and `blocked` result shapes. Operators: a codex PLAN turn now writes these sections, so a plan that previously failed review for their absence will now pass them; no config change is needed.

- **A codex usage limit no longer relaunches codex rows into the same wall, and every codex turn failure now names its cause (#4171).** Every codex turn path (PLAN, IMPL, FINALIZE, the plan revisions, stations and re-emit, gate repair, fix cycles, reviewer and engine roles) puts the turn's redacted terminal message in `blocker.details`. A turn that fails with "You've hit your usage limit" parks the new retry-eligible `blocker.reason: "codex_usage_limit"` and arms one host-wide codex hold (`codex_usage_limited_until` in `dispatch_state.json`) until the reset the message names, or `usage_limit_backoff_seconds` when it names none. While the hold is live the claim leaves codex-backend PENDING rows unclaimed and uncharged (`dispatch.tick` `skip_reason: codex_usage_limited`), Claude and opencode rows dispatch as usual, and the parked row is requeued at its own stage (`ticket.requeued` `reason: "codex_usage_limit_retry"`), uncharged while the hold is live and charged when it is not. `cw dev-queue status` and `cw doctor` show the hold, and `dispatch.usage_limit_armed` gains a codex variant with `backend` and `ticket_id` and no `client`. **Operator note:** lift the hold early with the new `cw dev-queue usage-limit clear-codex [--dry-run]` once the codex limit has really reset; it takes no client and runs no probe. A per-model limit holds every codex-backend row, and clearing it gives no lasting relief because the next row on that model re-arms the hold.

## [1.127.0] - 2026-12-14

### Removed

- **The repo review engine no longer parks a branch that edits it (#4331, RFC 0025 B1).** The engine-change park, `cw review engine preflight` and `cw review engine allow`, the `review_engine_modified` blocker reason and disposition, and `review.engine.guarded_paths` are gone; both the Claude-native and codex lanes review every branch with the default-branch skill, and a file the engine reads or runs outside the skill directory (one that `guarded_paths` used to list) now runs as the ticket branch has it. **Operator note:** a `clients.yaml` that still sets `guarded_paths` now fails to load with an error naming the key, so delete it before upgrading. Existing scope grants on engine clients stop being reused, because the review-policy fingerprint changed. A row parked `review_engine_modified` is released by a plain `cw dev-queue requeue`. Drain engine-client rows at or before REVIEW and re-run `scripts/install-skills.sh` when upgrading; a worktree still holding the old command doc fails at the missing `preflight` command until it merges the default branch. Old `review.engine_allowed` log lines are skipped with a warning, and the next event-inbox prune deletes them, so copy them out first if you want the record of past engine allows; remove that name from any `operator_channel_forward.event_types`.

### Changed

- **A codex review lane runs a skill with no `cw-engine.json` as one turn (#4332, RFC 0025 A1).** A skill with no manifest no longer parks the row as `review_engine_unsupported_backend`: the lane runs one `codex exec` turn that reads the materialized `SKILL.md` and follows it, the skill writes `summary.json` itself, and cw validates it with the same checks as `cw review engine record`. A manifest that is invalid or does not declare codex still refuses, and a skill with a valid manifest runs its roles as before. The turn runs under the read-only guard as `engine-turn`, uses no lean profile and no review profile, and fails as the new `engine_turn_failed: <reason>` (`codex_timeout`, `codex_model_capacity`, `codex_input_too_large`, `codex_error`; the first two are retried). `engine_no_summary` is retry-eligible on this path. `cw doctor` no longer warns for a codex lane with no manifest, and the codex harness now declares `skills` and `subagents`. **Operator note:** (a) a row parked with cause `no_codex_manifest` before this change is released by `cw dev-queue requeue <T> -c <C>` alone, with no config change; (b) the skill must write `.cw/review-engine/<round-id>/summary.json`, so a codex lane that runs a manifest-less engine needs a writable `sandbox_mode` in the codex configuration, and a read-only sandbox ends as `engine_no_summary`; (c) the turn's usage is recorded under the new `engine_turn` key of `Session.usage.by_stage`, so restart every cw process that shares the state dir on the new code and do not downgrade: an older process fails to load `sessions.json` once a session holds the key.

### Fixed

- **Review round ids no longer need a bare `python` on `PATH` (#4265).** Both round-id commands in the review stage now call `python3`; on a `python3`-only host the id came out empty and `cw review workspace init` exited 1.

## [1.126.0] - 2026-12-14

### Fixed

- **Reviewer frame-missing re-prompt names the hand-back delivery shape (#4191).** A reviewer whose frame was lost in a `SubagentHandback` call is re-prompted with the single delivery shape printed by `cw review workspace record-reprompt`, and `record-reprompt --handback` and `record-failure --handback` record the likely cause in the failure detail that the park quotes. Indented frames in a hand-back are recorded.
### Added

- **A codex IMPL retry re-applies the preserved edits of a refused attempt (#4252, #4166, RFC 0024 I2).** When the ticket's newest `refs/cw/refused-cycles/` ref carries a provenance record for the same client, ticket, repository, HEAD, base and plan, and its refusal was a repairable gate failure both before and after any repair turn, the next attempt applies its edits to the clean tree before the turn. The turn always runs, its prompt lists the restored files and the recorded diagnostics, and the file fence, growth guard, gate 2, every quality gate and gate 4 measure the restored patch plus the turn. The result carries `impl_restore:<outcome>`. The record gains `final_kind` and `merge_head` (both optional) and its manifest is `ref^1..ref`, so a ref stays valid after HEAD moves. No new event, config key or schema bump. Never applies to fix cycles, FINALIZE, repair rows or conflict merges. Executor-error refusals and records written before this change are still not restored.

### Changed

- **cw no longer passes `--sandbox` to codex (#4253, RFC 0024 S2).** Every `codex exec` (reviewer roles, the fix loop, PLAN and its stations, IMPL, FINALIZE, tracker IO, the capability probe) carries only `-c approval_policy=never`; the developer's codex configuration, including a repository's `.codex/config.toml`, decides the sandbox. Read-only roles' prompts now say "Do not write; cw verifies and refuses any change." Reviewer turns now load the developer's codex config (the lean profile drops `--ignore-user-config`) with each user- and system-layer MCP server disabled by name (`-c mcp_servers.<name>.enabled=false`); a declared server name outside `[A-Za-z0-9_-]+` fails the reviewer roles as `codex_error`. A degraded Test, Code Quality or SysAdmin Reviewer now lowers review health like any other role (the read-only-sandbox exemption is gone). `harness-capabilities` is `schema_version` 2, the review-profile record is `profile_version` 2 (`codex_user_config=loaded`), and the capability fingerprint drops `sandbox_mode`, so the capability cache re-probes once. **Upgrade notes:** (a) a host with no `sandbox_mode` and no project trust gets codex's default sandbox, which may leave IMPL and fix turns unable to edit: set `sandbox_mode` in your codex configuration before upgrading; (b) reviewer turns keep `--strict-config`, which now also validates the developer's and the repository's codex config, so an unrecognized key fails the reviewer roles.

### Removed

- **The `reviewer_sandbox_mode` and `fix_sandbox_mode` stage keys (#4253, RFC 0024 S2).** A `clients.yaml` that sets either key, at client or lane level, fails to load with a message naming the removal: delete them before upgrading. `SandboxMode`, `HarnessCapabilities.sandbox_modes` and `StageNeeds.write_sandbox` are removed, `cw doctor`'s capabilities row drops its sandbox segment, and the reviewer lean profile no longer passes `--ignore-user-config`.

## [1.125.0] - 2026-12-14

### Added
- **Read-only roles are verified around their own turn (#4249, RFC 0024 S1).** cw snapshots the worktree before and after every codex reviewer role, plan station, engine role and aggregator, codex PLAN and FINALIZE turn, and Claude confirm role: HEAD, branch, index, `git status`, content digests, the authoritative `.cw/` artifacts and every ignore source. A role that wrote is refused with the new blocker reason `read_only_role_wrote` (not retry-eligible) and nothing it produced is used: no document is persisted, no plan stamped, no comment posted, no PR created. An attributable write is pinned under `refs/cw/read-only-role-writes/<ticket>/<role>-<stamp>`, audited by the new `read_only_role.refused` event, and the worktree reset; anything else is left untouched. The tracker courier and the capability probe are checked against their scratch directories (new tracker-IO reasons `read_only_role_wrote` and `read_only_guard_snapshot_failed`). `cw review confirm` and `delta-confirm` exit 4 `worktree_mutated` with any pinned `recovery_refs`. The codex fix loop's cycle 0 and re-reviews now honor `review.tolerated_worktree_paths`. Recovery: `docs/dispatch-runbook.md`, "Park: `read_only_role_wrote`".

### Changed

- **Known limit: an unattended orchestrator stops getting pushes after about an hour (#3967; follow-up #4309).** The Claude daemon stops a finished or waiting session left unattached for about an hour, and its `cw-operator` pushes stop with it. Stay attached, or pin the session with Ctrl+T in `claude agents`. A stopped and restarted orchestrator session does not keep the `--dangerously-load-development-channels` flag, so it receives no more pushes; start a new one with `cw orchestrator-start`. cw adds no keep-alive and no scheduled wakeup.

- **The orchestrator agent has no `tools:` restriction (#3967).** Removing the orchestrator agent's `tools:` line gives the unattended orchestrator your full tool surface: every MCP server and connector, Skill, Monitor, and unrestricted Bash, subject to your permission settings. `acceptEdits` is unchanged and `disallowed_mcp_tools` still applies. The session has this while it consumes `cw-operator` events whose content can originate outside the machine. `disallowed_mcp_tools` covers MCP tools only and is not per client, and no new narrowing mechanism is added; ADR-0003's #3967 amendment records the acceptance. The agent is told not to arm a `cw orchestrate watch` Monitor unless the launch prompt says the channel server was not reachable. **Operator notes:** re-run `scripts/install-skills.sh`; the orchestrator no longer gets cw's injected hooks (the git-stash, hook-install and host-wide-kill guards never acted on it) or the per-worktree TMPDIR.

- **A new per-session attach is documented (#3967).** `docs/operator-channel.md` ("Attaching one session by hand") gives the inline `claude --mcp-config` command that subscribes any session to `cw-operator`; the proxy infers the client from the working directory.

### Fixed

- **A fix dispatch whose base merge would conflict parks instead of looping (#4182).** The fix dispatch parks the row `BLOCKED_ON_USER` as `fix_dispatch_merge_conflict` on the first conflict, keeps its handoff, and gives the operator the release order (merge the base, commit, push, requeue). A dirty round's `fix` also stays pending across hand-resolved base merges, so `converge status` no longer reports `loop_round` for them, and the review prose bounds a fix session that commits nothing.
- **`cw orchestrator-start` writes no hook or context files, so its session is no longer completed after its first turn (#3967).** It is DAEMON and non-headless, so its own Stop hook marked it COMPLETED and stopped it at the end of the first turn, and its `cw-context.json` made `cw guard-cwd` block Bash in the main checkout. A registered orchestrator now gets neither file. Before the spawn, cw removes its own files that a closed or completed session left in the workspace (only cw's entries in `settings.local.json`); files owned by a live or unknown session are kept and named on stderr. Stop completion and `cw spawn close` remove a main-checkout session's files. The liveness, idle-sentinel and class 8 wedge sweeps skip registered orchestrators, so a quiet orchestrator is no longer paged as stuck or completed by `cw doctor --reap`. The launch passes the channel flag as one `--dangerously-load-development-channels=server:cw-operator` token so the variadic flag cannot consume the launch prompt. The `cw orchestrator-start` help states the idle-stop limit (#4309).
- **One gate repair turn for a codex IMPL, and a provenance record in every preserved refusal (#4248, RFC 0024 I1).** A red quality gate, or ruff or mypy on the touched files, now earns one relabelled `impl_repair` turn before the run parks. The turn sees only the redacted gate diagnostics, the file fence and the bindings block; cw reruns every gate and still makes one commit. A refusal after the repair is typed `repair_failed` and carries the first refusal. Secret-scanner reds, baseline growth, dirtied gates and non-gate refusals are not repaired. The pinned `refs/cw/refused-cycles/` commit message now embeds a versioned provenance record (stage, base, plan digest, fence, manifest, refusal, repair), and `codex_fix.cycle_preserved` gains `stage`, `refusal_kind`, `provenance_version`, `provenance_sha256` and `ref_object`. No new event, config key or schema bump. **Operator note:** once a session holds an `impl_repair` usage key, any older-code cw process sharing the state dir (an unrestarted `serve`, a worktree `uv run cw` on an older base) fails to load `sessions.json`, because `load_state` validates the whole `CwState`. Restart older cw processes on the new code; downgrading is unsafe.

- **A plan's Critical Files block is no longer recorded as decided scope (#4271).** A `### Critical Files for Implementation` block under `## Non-Goals` (or another decided section) recorded its heading and each file as a non-goal, so `cw review decided` and reviewer prompts could mark the files under review as out of bounds. The block is now skipped. Rows that already carry such entries keep them: constraints are append-only (retraction is #2968).

## [1.124.0] - 2026-12-14

### Added

- **A codex PLAN gets one format re-emit per dispatch for named mechanical gates (#4247, RFC 0024 D-P8).** A plan that fails only `scope_tier_line`, `files_modified_heading` or `working_plan_heading` gets one read-only re-emit turn. cw keeps the re-emit only when its text changes nothing but the named fixes, then reruns every gate on it; a refused re-emit keeps the original block. The budget is shared across revisions, the re-emit is not an unproductive attempt, and its tokens are recorded.
- **`cw usage-report --flow`, `--client` and `--orchestrator-rollout` (#4244, RFC 0024 M0).** `--client` (repeatable) limits the whole report to those clients. `--flow` appends per-ticket flow counts, labelled `T01`, `T02`, ... in first-dispatch order with no client, ticket id, session, path or text: dispatches, in-flight sessions, recorded station and review-role calls, plan revisions, requeues by reason, recorded resolutions, operator and plan-stage constraints, regressions, accepted plans, plan outcomes, terminal Plan Reviewer MUST_FIX and tokens per usage stage, plus pooled spend per accepted plan. It reads the event inbox and, for the first time, the dated event archives. `--orchestrator-rollout` (needs `--flow`) adds the fleet's human reply counts and the orchestrator's token delta from a codex rollout. A figure with no record is `null`, never zero; without `--flow` the output is unchanged. The sprint baseline is committed as `docs/rfc-0024-m0-baseline-2026-12.{md,json}`.
- **Codex PLAN findings ledger (#4245, RFC 0024 P1).** Every codex PLAN exit records the Plan Reviewer's findings (never Plan Soundness's) in a content-addressed per-ticket ledger under `state_dir()/plan_ledgers/<client>/<ticket>/`, with stable `PF-<lineage>-<n>` ids, the plan section each one cites and whether the draft was reviewed. The row carries the ledger's sha256 in the new `plan_ledger_digest` field (dev-queue schema v68). A ledger whose file is missing, tampered with or unreadable blocks the stage `codex_error` (`plan ledger untrusted: <reason>`, not retry-eligible) before any park comment, revision turn or `.cw/plan.md` write. A refused write (over a size cap, a disk error, a lock timeout) does not block: it keeps the previous ledger, truncates nothing and adds the friction token `plan_ledger_not_recorded: <error class>`. A published plan completes the lineage; unresolved `SHOULD_FIX` and `decision` findings carry into the next one. Nothing gates on finding content yet. **Downgrade hazard:** an older cw that resaves the queue drops the digest, and the next PLAN starts a new lineage without the old open decisions.
- **Codex Plan Reviewer rule classifier, record-only (#4246, RFC 0024 P2).** The Plan Reviewer uses its own output schema with a closed rule list. cw records each would-be downgrade and each station's spec hash in `friction_highlights`. Gating is unchanged.
- **Offline replay of the plan rule bar (#4251, RFC 0024 P9).** `scripts/replay_plan_rule_bar.py` scores the frozen M0 corpus against the closed rule list with no model call. `freeze`, `replay` and `check` keep private inputs out of the repo and commit only aggregates and case labels. The recorded set is model-labelled, so it cannot open the P10 gate; the committed report reads closed until a canonical set, verified handling for every material obligation and all three named cases are present.

### Changed

- **Plan Soundness may pass on a confirmed-missing optional document (#4250, RFC 0024 D-P7).** The Soundness station's typed verdict and degraded causes (`ARCHITECTURE.md` is the only optional document) let a degraded station pass when cw confirms the file missing from the worktree and from `HEAD`. A present document, a `RISK` or `MUST_FIX` verdict, a finding, or any other cause still blocks. Each waiver is recorded as a `friction_highlights` token. The Plan Reviewer is unchanged.
- **The codex IMPL and FINALIZE run modules are split by concern (#4174).** `cw.codex_impl._run` keeps the turn and the flow, with the pre-turn steps in `_pre_turn` and the post-turn gates, commit and push in `_post_turn`; the FINALIZE ship tail (mergeability, Step 4d, the arm and the verification) moves from `cw.codex_finalize._run` to `_ship`. Functions are moved verbatim and the public entry points are unchanged. No behavior change.

- **Quality gates and finalize pushes run as gate jobs with no time limit; a gate that was not run parks `gate_not_run` (#4267).** A Claude-native worker runs each `/prep-pr`, ship-it and finalize quality gate, and each `git push` at those sites, through the new `.claude/scripts/gate_job.py`: a detached job it starts or attaches to, then polls (`CW_GATE_JOB_PENDING` with `elapsed_s` and `pgid`, information only) until `CW_GATE_JOB_DONE` gives the verdict. No gate has a ceiling and no timer acts; an operator ends a hung job by hand with `pgrep -a -g <pgid>` and `kill -TERM -- -<pgid>` (`docs/dispatch-runbook.md`, "Hung or slow gate job"). While a job is live the Stop hook blocks the headless turn from ending (new early-return reason `gate_job_running`) and `cw result emit` refuses. Three lost jobs or three errored calls for one gate park the new `gate_not_run` reason and disposition at finalize: operator-gated, not regress-eligible, no attempt charged. `gate_timeout` is no longer produced and is kept for stored rows; `quality_gates.timeouts` no longer bounds a Claude-native gate run. `cw guard-busy-wait` exempts a lone `gate_job.py run` poll from its repeat rule only. Survival of a job across `claude stop` is untested. Without the script, workers fall back to the foreground path with a `gate_job_unavailable` friction line. **Operator note:** re-run `scripts/install-skills.sh` to install the new script.
- **Impl, review and the Step 2.5 gates run as gate jobs too, and no gate or agent has a clock (#4268).** The impl and fix agents run every quality gate and `git push` as a gate job, and the main session runs Step 2.5 gates 1, 3, 4 and 5, the monolith Mitigation 1 fence and the Step 3b fix gate (`step3b-tests`, `step3b-ruff`, `step3b-mypy`) as gate jobs. A gate there that is not run parks `gate_not_run` at the stage it was in (`stage2_impl` or `stage3_review`, `retry_eligible: false`, no fix cycle consumed); a subagent reports it as `not_run (gate job): <line>` and the main session runs it. The opencode impl and review prompts carry the same rule (`cw.models.gate_job_rule`). Worker Execution Discipline rule 1 keeps `timeout 120` for network calls only, and no agent spawn has a wall-clock limit: a spawn that errors or returns nothing is `agent_block`. ADR-0014 records the invariant: no path ends a gate job because time passed.

- **Conflict repairs run as detached jobs with no time limit (#4269).** The CHANGELOG and declared-path repair recipes no longer run inside the dispatch tick: each repair is a job process, one per repository, harvested on a later tick. The repair and verify commands, the CHANGELOG freeze gate, and `cw worktree changelog-sync`'s hooked merges and commit run with no deadline. `repair_timeout_seconds` and `verify_timeout_seconds` stay valid but bound nothing; their sum is the age at which a running job pages `session.needs_attention` (`paused_status: repair_job_slow`) once. New `pr.action_failed` dispositions: `row_changed`, `recipe_disabled` and `repair_job_lost` (all retried) and `repair_job_cancelled` (`kill -INT` on the job). A config or queue that cannot be re-read before the push is `row_changed`, and nothing is disarmed or pushed.

### Fixed

- **A FINALIZE merge-conflict regress now tells IMPL what conflicts, and IMPL cannot report done while it does (#4145).** An IMPL row whose branch conflicts with its base gets `queue_metadata.merge_conflict` (`{base, base_sha, conflicted_files, omitted}`) in its cw-context (schema v26). `cw result emit` refuses a `stage_complete` at `stage2_impl` while HEAD still conflicts, naming the files, and the `branch_behind_main` gate now parks a conflicting IMPL completion as well as REVIEW, on the consume path and the Stop hook; a plain `requeue` re-runs IMPL to resolve it. On codex, every conflicting IMPL row now merges `origin/<base>` and resolves it in the turn instead of blocking `impl_failed` `merge_conflict_with_default_branch`, and a past-S2 row whose base conflicts runs a turn instead of advancing. A codex IMPL run whose base moves into conflict during the turn ends `blocked` / `impl_failed` naming the files instead of `stage_complete`. That merge is not started when it would overwrite an ignored or untracked worktree file; the row blocks naming the paths. Both of these blocks name the hand release (merge, push, `requeue --stage review`) for the rows a plain re-run does not serve. A conflict turn is held to the plan for every change beyond git's own merge and the conflicted files, so it can no longer edit, revert or delete a file the base changed cleanly.
- **`cw queue peek` no longer attributes an unrelated PR to a session (#3988).** A PR link in any tool output (a file, issue or log read) was treated as the session's PR, and a merged one could recommend STOP on a healthy worker. A PR now counts only from the sentinel, the row's own `pr_url`, or `gh pr create` output verified on the ticket's branch in the client's repo.
- **Claude-hosted headless workers are refused `pkill` and `killall` (#4062).** Both match by name across the whole host, so one worker could kill another worktree's test run. `cw guard-host-kill` refuses `killall` and unscoped `pkill` in a Claude-hosted headless worker's Bash call. It is best-effort: other spellings, such as `kill $(pgrep ...)`, still get through. Codex and opencode workers have no guard and get the rule as prompt text only. The local aider executor gets neither.
- **The channel servers stop on SIGTERM and SIGINT with a client connected (#4030).** `cw queue-channel serve` (including its `/sse/operator/` route) and `cw pr-channel serve` previously ignored SIGTERM and SIGINT once any SSE client had connected, and needed `SIGKILL`. A departed client's handler now ends without waiting for the next event, and the session end cancels the drain, so uvicorn's graceful shutdown completes.

- **Codex IMPL no longer lets a turn edit its own scope allowance (#3920).** cw pins `.cw/plan.md` before the turn and restores it right after, even when the turn raised, so an edited plan can neither widen gate 2 nor persist for the next run (`.cw/` is git-excluded, so it was invisible to the diff). A changed plan adds the `impl_plan_edit_reverted:` friction token and keeps the turn's version as `.cw/plan.md.bak-<ns>`; a restore that fails parks `impl_failed`. Gate 2 now measures a scratch copy of the plan text with the worktree's `pyproject.toml` thresholds beside it, so a `.cw/pyproject.toml` cannot raise the allowance either. The claude-native gate 2 is unchanged (#4262).
- **A lone `cw review converge confirm-job` poll is exempt from the busy-wait repeat rule (#4268).** Polling a detached confirmation round by its job id no longer trips the third-identical-call refusal; a compound or wrapped call is still checked.
- **Step 2.5's temp worktree is no longer removed before the gates that use it (#4268).** The setup fence's EXIT trap removed `$TMPWT` when its own call ended; the claim, the worktree, every check and the cleanup now live in one gate job shell, and gate 2 diffs refs from the session worktree.

### Removed

- **`prep_pr_state.py gate-elapsed` and the gate poll limit (#4268).** `GATE_POLL_CEILING_SECONDS` and the `poll_ceiling_s` key are gone; `gate-timeout` values are a slow-gate signal threshold only.

## [1.123.0] - 2026-12-13

### Added

- **Per-session `cw-operator` subscriptions (#3979).** `cw queue-channel serve` keeps an in-memory registry of `cw-operator` connections and filters each one's pushes by its subscription: one client, optionally narrowed to lanes and tickets, by the rule `cw orchestrate watch` uses. The proxy serves four MCP tools: `subscribe` (replace the scope), `status` (the scope, the parked and stuck rows in it with their next command, and overlapping sessions), and `mark` / `unmark` (advisory notes that you are working on a ticket or PR, shown to other sessions in `status` and as `peer_marks` on pushes). `GET /operator/presence?client=&lane=&ticket=` answers whether any connected session's subscription matches a row. The new `/operator/` routes carry no authentication and are for loopback use, like `/sse/operator`. Nothing is persisted, no orchestrator event is recorded and no dev-queue row changes. See `docs/operator-channel.md`.

### Changed

- **An operator proxy without `--client-id` now infers its client (#3979).** It subscribes to the client of the working directory, as `cw orchestrator-start` infers it. When inference fails it subscribes to nothing, logs the reason at ERROR and pushes `subscription_empty`; a dispatched worker subscribes to nothing at warning level. A subscribed session no longer receives client-less pages (fleet-wide `session.needs_attention`); read them with `cw event tail`. A proxy against an older server forwards nothing and pushes `subscription_unsupported`: restart `cw queue-channel serve` first, then the sessions.

### Fixed

- `cw dev-queue requeue --stage` now changes the stage of a `PENDING` row in place, forward or backward, keeping its operator constraints, resolutions, priority, `attempts` and `unproductive_attempts`; a forward move zeroes `regress_attempts` and a backward move counts as a regress, with a regress's resets (#4051). It used to refuse and advise `remove` plus re-add, which silently discarded that state. The refusals that still name `remove` (a stage missing from the lane pipeline) now say what removal discards, and `remove` prints a stderr warning when a deleted row held operator constraints.
- **The attention digest is scoped per session (#3992).** Each connection's `session.needs_attention.digest` holds only the entries in its subscription, with `count` and title recomputed; a connection with none gets no digest. A client-scoped session no longer misses the digest entirely.
- **Stop-hook early returns are visible (#4034).** Every early return of `cw signal-stop` now logs its reason on the `cw.cli.stop_hook` logger, and records the new non-paging `session.stop_hook_early_return` event for a DAEMON session (reasons such as `background_tasks_pending`, `session_settled`, `no_sentinel_deferred`; see `docs/events.md`). A finished fix session is also completed by a reconcile backstop (below), so its row is released without an operator.
- **Rule 5a no longer runs git under `sessions_lock` (#4053).** The finalize regress measures `MERGE_HEAD` by reading the worktree's git directory, not by launching `git rev-parse`, and resolves its worktree without the verifying branch probe; the IMPL-gate re-check covers the dropped checkout guard. ADR-0019's allowlist stays empty. A lock-discipline test pins the behaviour.
- **Concurrent all-core test runs queue on a host-wide slot instead of oversubscribing the host (#4035).** `.claude/scripts/gate_slot.py` takes a `flock` on `~/.cw/gate-slot.lock` for a `pytest -n auto` run at `/prep-pr` Step 7, finalize Steps 4c.1b, 4c.5 and 4c.6, and the monolith Mitigation 1 fence. A busy slot makes the call wait 160s, skip the command and exit 75 with a `CW_GATE_SLOT_BUSY` line; the worker re-issues it (Worker Execution Discipline rule 7) and nothing parks. Exit 75 is reserved for the slot: a command's own exit 75 is reported as 1. A holder older than 2700s, or a fault in the slot's own files, runs the command unslotted with a `CW_GATE_SLOT_BYPASSED` line. `detect-gates` marks such gates `host_slot: true` and `prep_pr_state.py` gains `gate-run <name>`. Impl-stage gate 3 and the deferred gate rows are not slotted yet (#4143). `[tool.coverage.run] core = "sysmon"` shortens a local run. **Operator note:** re-run `scripts/install-skills.sh` (new script); finalize and monolith full-suite gates now queue host-wide; the off switch is the file `~/.cw/gate-slot.off`; worktrees cut before this change run unslotted.
- A converged ledger now supersedes a stale codex MUST_FIX verdict by the backend
  of the loop round that reached the clean head, not the ledger's top-level
  `loop_backend` (#4231). `converge init` restamps `loop_backend` from the lane
  running it, and the codex lane still refuses a ledger that is neither stamped
  `codex` nor holds a codex loop round. A confirm or delta round never decides
  the backend.
- **The CHANGELOG freeze hook accepts a merge that brings in several releases at once (#4229).** While `MERGE_HEAD` exists, tags reachable from it count as released, so a branch several releases behind merges in one commit. Incoming released sections are now also compared with their tags at that commit.
- **A fix session whose turn ended releases its row without an operator (#4034).** Reconcile now completes a FIX-purpose daemon session when the harness roster reports its `state` as `done`, a RUNNING row still names it as the fix dispatch, no background work is draining and its transcript has been quiet for `sentinel_unrouted_check_seconds`. It records `session.completed` with `reason: "fix_turn_ended"`, queues the worker stop, and the row returns to PENDING on the same tick for a fresh review round. The roster `status` is not read. Recorded as ADR-0014 `Clarification (#4034)` and an ADR-0006 amendment. When the Stop hook deferred on `background_tasks`, expect the release about 31 minutes after its last deferring Stop.

## [1.122.0] - 2026-12-11

### Added

- **Opt-in operator continuity (RFC 0023, #4220–#4226).** `cw dev-queue continuity` and `cw operator-channel continuity` share scoped ticket views and conditional actions. A trusted launcher can hand off one ticket, request an outcome and enable recovery of one malformed native reviewer. Recovery preserves successful peers and leaves approval and independent confirmation in place. Review history explains repeated reads. See the [pilot and delivery limits](docs/operator-continuity-mcp.md).

- **The review attestation and PR sign-off name each round as full or delta (#4115, RFC 0022 R4).** A clean-mode attestation gains an optional `rounds` object, `{full, delta, confirm}`: the full and delta round counts of the converged ledger epoch, each round read through `round_read_mode`, and whether the final confirm round read `full`, `delta` or `none`. `cw review attestation check --json` adds a trailing `rounds` key (a claim, never a verdict input; `null` when not reported), and the PR sign-off section adds a `- review rounds:` line after `- risk:`. No schema version moves. An attestation written before this change, or by a blocking-mode client, reads `not reported`, never all-full.

- **A claude-native worker spawn applies its worker profile (#4106, RFC 0022 P3).** For an opted-in client or lane, a worker spawn or daemon resume loads only the resolved MCP servers and no output style. An unresolved name is left out and reported. An unresolved `tickets` route leaves MCP and output style unchanged. Resolved definitions are copied to a mode 0600 file under the cw state directory.
- **`cw usage-report` shows pipeline stage cost, start-context carry and subagent share (#4103, RFC 0022 M3).** A new "Pipeline stage cost" section (and `attribution` key in `--json`, with `cost_unit`, `by_pipeline_stage` and `total`) gives one row per `Session.stage`, then `unknown`, then `all`: cost in input-token equivalents (uncached input 1x, cache write 2x, cache read 0.1x, output 5x; not dollars) over Claude transcript records only, cost share, start-context carry share, subagent share, subagents per session and sessions per ticket. Codex sessions count as "no ratios" and sessions without usage as "no usage"; a unit sum with no covering session is `null` (text `n/a`), never 0. Carry share is an upper-leaning estimate that can exceed 100% and is not clamped. The token tables still leave out subagent spend, and the footer now says so. `docs/start-context-baseline-2026-12.md` records the first report-produced baseline, which R5 compares against.
- **`cw skills install`: skills ship in the release (#4111, RFC 0022 K4).** The wheel now carries cw's skills, commands (except project-scoped ones), subagents and helper scripts under `cw/data/`, and `cw skills install [--force]` copies them into `~/.claude/`, so a `uv tool install` user no longer needs a clone. It shares `~/.claude/.cw-skills-manifest` and the agent baseline with `scripts/install-skills.sh` and adds `~/.claude/.cw-skills-receipt.json` (version and per-file sha256). Files cw wrote are upgraded in place; edited or foreign files are refused (exit 1) and `--force` saves each one under `~/.claude/.cw-skills-backups/` first. Owned checkout links become copies, unmodified orphans are pruned, and foreign files are never touched. The release notes' install snippet now runs it. Closes #1536 (see docs/INSTALL.md for the decision).

### Changed

- **Project scope comes from frontmatter (#1089).** A command or agent marked `project-scope: true` in its frontmatter is never installed globally; `scripts/excluded-commands.txt` and the hardcoded agent list are gone. `ship-it.md` and the `spike-isolated` agent carry the key, so what installs is unchanged.
- **`cw doctor`'s `skills-commands-drift` checks every shipped file on a release install (#4111).** On a git or registry install it compares every file packaged in the installed cw with `~/.claude/`, names links into a checkout of another version and files cw no longer ships, and ends `Run: cw skills install` instead of a clone command.
- **`scripts/install-skills.sh` keeps real copies it replaces or prunes (#4111).** A command or skill directory that differs from the checkout's, and any non-link command, skill or script it prunes, is saved under `~/.claude/.cw-skills-backups/` with a `WARNING: kept a copy of ...` line first. A completed run removes the release receipt.

### Fixed

- **A wheel-file install is no longer treated as a checkout (#4111).** `uv tool install dist/*.whl` records the wheel's `file://` URL with PEP 610 `archive_info`; `cw doctor` now classifies it as a release install instead of running git against the wheel path and warning that it could not list tracked files.
- **`cw usage-report` no longer fails with an `ImportError` in a fresh process (#4103).** Importing `cw.session_retention` first closed a cycle through `cw.reconcile` back to `cw.session_retention`, so `cw usage-report`, even `--help`, raised `cannot import name 'find_session_by_id'`. The fix-agent recipe now imports it where it is used, and every top-level command is checked to resolve alone in a fresh interpreter.
- **An autofix-only commit after a clean review round gets a delta re-review, and fix commits are lint and format clean (#3729).** `cw review converge verify-tip` reports `delta_confirm_eligible` with `autofix_files` for plain commits after the clean round, and `delta-confirm` records a `kind=delta` round only when HEAD's tree equals the repo's own ruff autofix output on the clean sha, reading the commands, the `detect-gates` script and the tool config from the default branch and installing ruff from its `uv.lock`; anything else is a full round. The codex fix loop runs each gate's declared autofix before the gate (`autofix_first`), and the claude-native fix agent's prompt now says to run the repo's autofix before each commit.

## [1.121.0] - 2026-12-11

### Added

- **Zero-grant recovery of an adopted `plan_scope_drift` park (#4042).** `cw dev-queue recover-plan-scope-drift <ticket> -c <client> --action replan|retry-original-plan --expected-head <sha> --expected-park <token>` grants no file. `replan` returns the row to plan (claude-native or codex) and holds it until the operator signs a freshly reviewed plan with `cw dev-queue approve`; on claude-native cw verifies both review stations from the harness's subagent records, not from signoff markers. `retry-original-plan` re-runs impl on the unchanged signed plan after its external blocker, recorded while open with `cw dev-queue prerequisite --expected-park`, merged and cleared the park; an ordinary approval with no plan fingerprint records no signature, and a squash-merged blocker needs a replan. A dispatched worker is refused and recipes never sign; an authorized external queue supervisor may run the verb unattended while the dispatch loop is healthy. **Downgrade warning (dev-queue schema v67):** an older cw drops holds and receipts on save, so a returned plan could advance unsigned. Before any older cw touches the queue, stop `serve`, drain affected workers, and sign or `cw dev-queue remove` every unsigned held row and open retry (cancel is not enough), or keep the older install isolated from this state directory. See the runbook, "Plan scope drift recovery".
- **`large_tier_release`: a lane can let a clean engine review clear the large-tier ship check (#4209).** New per-lane setting `lanes[].large_tier_release` (`approval` default, `attestation`, `off`) with a client-level default `large_tier_release`; the lane wins, then the client, then `approval`. Under `attestation`, finalize Step 4.0 (`cw review check-approval`), the dispatch claim gate and the repair fence all treat a review sign-off attestation as the approval when it is `valid` for the shipping head, names the client's configured `review.engine.skill` (a `null` engine never counts), is a `PASS` with `counts.must_fix` 0 and no overrides, and was written at most 14 days ago; any failed condition parks exactly as before, with the reason in the park detail. `off` lets a `large` tier through for the lane. A lane left at the default behaves as before. `cw dev-queue show` prints a `large_tier_release:` line (mode, the config tier that set it, last rule used) and `--json` an additive `large_tier_release` object. `cw review check-approval` prints the rule on stderr for a lane that is not on the default. See `config/CONFIG_REFERENCE.md` and `docs/headless-contract.md` section 13.6a.

### Fixed

- **Finalize's MUST_FIX override check also supersedes a stale codex verdict when HEAD is past the converged ledger head by only commits finalize's tip rule tolerates (#4196).** `check_must_fix_override.py` now also reports `clean` when HEAD is past the ledger's `last_clean_sha` by merges of `origin/<default-branch>` and work already on it, where `<default-branch>` is cw-context `base_branch`, else `world_state_snapshot.origin_main_branch`. Any other commit, a non-converged or codex-looped ledger, an abbreviated sha, an unresolved or unfetched `origin/<default-branch>` ref, or any git failure blocks exactly as before. Operator note: the script never fetches, so run `git fetch origin <default-branch>` first.

## [1.120.0] - 2026-12-09

### Changed

- **Codex loop rounds record their review basis (#4114, RFC 0022 R3).** Every built-in codex loop round on the ledger, the dirty fix-loop passes and the final clean pass, now carries a `basis`: `delta` with `prior_head` and `prior_round` when the pass's baseline is the ledger's prior head and the shared trust rules hold, otherwise `full` with a reason. `BasisFullReason` gains two values the codex lane records in-process, `loop_reentry` (cycle 0 over a non-empty epoch) and `loop_baseline_mismatch` (the pass's baseline is not the ledger's prior head). On this lane `full` with a trust reason means "not a trusted delta", not "read the whole branch". Recording only: what each codex pass reads is unchanged, the confirm round and engine rounds keep no basis, and there is no version bump.
- **A `clients.yaml` that sets `backend: local` now fails to load (#3995).** The error says the backend was removed and names `opencode`, `codex` and `claude-native`; `cw doctor` reports it as a `clients.yaml` parse failure and `cw config show` exits 1 with the same text. A stray `endpoint:` key is ignored with one warning per process.
- **A persisted `aider` liveness handle still loads (#3995).** A dead one parks `unexpected_error` at its stage entry instead of synthesizing a result from git; a recorded `aider` whose worktree holds only an opencode launch log is still harvested as opencode.

### Removed

- The interactive session commands `cw start`, `cw bg`, `cw resume`, `cw done`,
  `cw watch` and `cw daemon` are removed from the CLI, with no stub or
  deprecation shim (RFC 0013 A1). `cw list`, `cw status`, `cw peek`, `cw guide`
  and `cw completion` are unchanged. The `cw.tui`, `cw.session` and
  `cw.prompts` modules are deleted with them; `cw.history` is kept as the live
  audit trail. For the replacement, close a finished session with
  `cw spawn close <name>`. `cw worktree gc --apply` removes worktrees of merged
  PRs (add `--include-closed` for closed ones), and any other worktree is
  removed with `git worktree remove <path>`.
- **The aider-based `local` executor is removed (#3995).** `cw.executor.local`, `cw.local_runner`, the git-synthesis harvest path for aider, the `local` doctor and capability surface, the `Harness.LOCAL` binding key and the `StageExecutorConfig.endpoint` field are gone; OpenCode and Codex are unchanged. The `pathspec` dev dependency, which only the aider ignore-file test used, is dropped. `docs/spikes/local-executor-findings.md` and `scripts/probe_executor.py` are deleted.

### Added

- **Later claude-native clean-mode loop rounds can be delta rounds, and `cw review converge roster` picks their reviewers (#4113, RFC 0022 R2).** A delta round reviews the change since the prior round's head and verifies each open finding. A still-open finding is re-reported with the same identity, so the first fix verified incomplete makes `record-round` answer `stop_not_converging` and the ticket parks `review_not_converging` (the existing oscillation stop, unchanged). An in-flight ticket's first round after this change is `full/base_changed` and heals after one round that echoes its basis.
- **`cw usage-report` reports token spend by model and by stage over recorded usage (#3551, RFC 0018 C4 follow-up).** The read-only command sums `Session.usage` in a window (`--days`, `--since`, `--until`; default the last 7 days, placed by `completed_at` else `started_at`) and shows tokens per model and per stage, with dollars per model only where `model_prices` priced the model (`no price`, never `$0.00`; a partly priced model shows `$X.XX (priced N of M sessions)`). Unavailable and unknown usage is counted, never summed as zero, and subagent spend is not included (`includes_subagents: false`). The default output carries no client, ticket, session, branch or path, and model strings that are not plain names merge into an `other` row; `--include-identifiers` adds `by_client` and `by_ticket` and raw model strings, except path-like ones (containing `/` or `\`, or starting with `~` or `.`), which stay in `other`. `--json` carries `schema_version: 1`. Only the hot state file is read: a stderr notice and `archived_files_not_shown` count archive files that may hold in-window sessions. `Bash(cw usage-report:*)` joins the orchestrator permission allowlist.

- **A profiled claude-native worker narrows its skill listing and plugins (#4107, closes #3410, RFC 0022 P4).** A claude-native DAEMON worker spawned into a linked git worktree merges `disableBundledSkills`, the claude.ai sync switches, a `skillOverrides` ceiling and `enabledPlugins` into its `settings.local.json`. Every known plugin outside the resolved profile is set `false`, hook-bearing ones included, and the spawn logs each one at INFO under `cw -v` (`extra_plugins` is the keep path). User-level skills and commands are set `off`, except the pipeline's named ones. Repo-owned names are never overridden, cw never loosens a value the operator set, and an unreadable operator file fails open with a WARNING. `cw doctor` names a failed read in the `harness-capabilities` row. Codex, opencode, local, orchestrator and main-checkout spawns are unchanged.

### Fixed

- **Finalize's MUST_FIX override check no longer blocks on a stale codex verdict that a converged clean-mode review has superseded (#4187).** `check_must_fix_override.py` now reports `clean` for a blocking `.claude/review-verdict.json` when this ticket's converged non-codex ledger (`.cw/review-convergence.json`) reviewed a strict descendant of the verdict's `reviewed_sha` and HEAD equals the ledger's `last_clean_sha`. Any other state (no ledger, a foreign, unconverged or codex-looped one, HEAD moved, git unavailable) blocks exactly as before, and `approve --override-must-fix` is unchanged.

- **The `cw-operator` channel forwards what the attention watch pages on (#3976).** The bridge now reuses the watch's classifier and rules: its default forward set adds `session.timed_out`, `session.reap_proposed`, `session.stage_timed_out_retried` and `session.phantom_reverted`, a repeat of a watched type is suppressed until a clear type resolves it, every forwarded watched push carries `next_command`, and an ephemeral `task.pending_stuck` push is sent when the stuck-pending scan finds a stuck task. The `operator_channel_forward` override stays authoritative, and pushes stay live only.

## [1.119.0] - 2026-12-08

### Added

- **Start context in `cw session show` and an advisory `cw doctor` check (#4102, RFC 0022 M2).** `cw session show` adds `start_context_tokens:`, one `usage_model <name>:` and `usage_subagent <name>:` line per model and subagent, and `usage_subagent_transcripts:` when non-zero; the `usage:` line is unchanged, and `--json` already carried these fields. `cw doctor` adds one `start-context/<client>/<lane>/<stage>` line per group, the median start-context tokens over the last 7 days from the hot state file; it is informational only (`ok`, never a warning or failure). New claude-native sessions now record `Session.stage` from the staged pipeline; older sessions and fix-agent sessions show `unknown` (and `stage: None`).

- **Harness capabilities declare context narrowing, and `cw doctor` reports a worker profile's reach (#4105, RFC 0022 P2).** `HarnessCapabilities` gains two required fields, `mcp_context_narrowing` and `skill_context_narrowing`, each a closed `ContextNarrowing` (`narrowable`, `inherent`, `none`). Claude-native declares both `narrowable`; codex declares MCP `inherent` (every non-target server is already disabled per argv) and skills `none`; opencode and local declare both `none`. `schema_version` stays 1. The `harness-capabilities/<client>/<lane>/<backend>` row appends a profile clause only when a worker profile resolves for that lane: `profile applied`, `profile partly applied (not narrowed: <categories>)` or `profile not supported`, with any extras the harness cannot honour named. The clause never changes the row's severity, and a client with no profile gets byte-identical output. Nothing in dispatch, pre-flight or spawn reads the new fields. The private `_effective_profile` is renamed `effective_worker_profile` (body unchanged), the shared block selector for the resolver and doctor.

- **Claude-native sessions record token usage at the Stop hook (#4101, RFC 0022 M1).** `cw signal-stop` reads the session transcript before it takes `sessions_lock`, and `Session.usage` is set in the same write that marks the session `completed`. `SessionUsage` gains `start_context_tokens` (the first model turn's prompt size), `subagents` (spend by model, kept out of `total_tokens`) and `subagent_transcripts`, all in `cw session show --json`. `UsageUnavailableReason` gains `transcript_missing` and `transcript_unreadable`; an unavailable record is never zero. On the hook-routed headless path the tokens are also added to `TicketTask.total_tokens`, once, when the row is routed. `total_tokens` counts cache reads, so it is not a billing proxy. `cost_usd` is still not recorded. Sessions completed by any other writer keep `usage: none`.

- **`cw review converge basis` derives the built-in roster's review basis (#4112, RFC 0022 R1).** The read-only command prints `full` with a `full_reason` (a closed `BasisFullReason` set) or `delta` against the prior round's `prior_head`/`prior_round`, with `diff_base`, `next_action` and `head`. An optional `basis` field on the `record-round` payload echoes that output; cw re-derives it before anything is written and refuses a mismatch with `basis no longer matches the convergence ledger; rerun review`. `RoundRecord` gains `basis` and `unread` (both dropped from dumps while unset), and the new `derive_round_basis`, `verify_round_basis`, `round_read_mode` and `round_prior_head` accessors give one place to ask whether a round was a delta. Engine behavior, `RoundKind`, `schema_version` and the engine's `review_input` are unchanged.

- **An opt-in worker profile block on clients and lanes, with a resolver (#4104).** `clients.yaml` accepts `worker_profile` on a client and on a lane, with two keys, `extra_mcp_servers` and `extra_plugins`; `{}` opts in with no extras, and an absent key keeps today's behavior. A lane's block replaces the client's wholesale. Config load checks structure only (unknown key, blank or duplicate entry). The pure resolver `cw.worker_profile.resolve_worker_profile` derives the servers, plugins and skill sources from `bindings` plus the extras. Nothing consumes it yet, and an older cw rejects the key.

### Changed

- **The ticket-cited rules in the four core stage docs are inventoried (#4110, RFC 0022 K3).** `scripts/stage_doc_rule_inventory.py` cuts the plan, impl, review and finalize docs into blocks and lists the 276 that cite a ticket, each classified `enforced`, `guidance` or `obsolete` with evidence. The committed snapshot is `docs/stage-doc-rule-inventory-2026-12.yaml` and the findings doc, rendered from it, is `docs/stage-doc-rule-inventory-2026-12.md`. `validate --repo` resolves every enforced row's evidence and `check` reports drift against the live docs. It changes no stage doc; the operator decides the rewrite from this inventory.

- **Reviewers are told shipped skills and commands carry no internal project state (#4109).** `.claude/review-extras.md` now states the rule for every review lane: a diff that adds ticket numbers, dated operator notes or incident narrative to `.claude/skills/` or `.claude/commands/` is MUST_FIX. A guard test pins each shipped doc's ticket-reference count so it can only fall.

- **`review-sweep.md`'s six reviewer roles are settled as ad-hoc, prompt-defined roles, not registered agents (#2253).** `silent-failure-hunter`, `pr-test-analyzer` and `type-design-analyzer` were written in the kebab-case style of registered agents but never had a definition in this repo, which made a reader take them for agent types. They are renamed `Silent Failure Hunter`, `PR Test Analyzer` and `Type Design Analyzer`, matching the other three, and the role note says where the names come from (the `pr-review-toolkit` plugin) and why the repo keeps its own `Test Reviewer`. No agent file is added and every role still spawns as `general-purpose` with an unchanged prompt, so review behavior does not change; only the `[Agent Name]` prefix on posted comments for those three roles reads in Title Case.

- **An idle dispatch loop no longer appends identical `dispatch.tick` events (#4026).** A client-wide tick with `skip_reason: no_pending`, nothing claimed, pending, running or occupied and no `last_error` is skipped when its payload equals that client's previous tick; any change, and every non-idle or per-task tick, is still logged. The latest tick per client is kept in the `dispatch_client_ticks.json` state-dir sidecar, and `cw dev-queue status`, `cw dev-queue show`, `cw orchestrate status` (without `--since`) and the watchdog's dispatch-liveness check read it, so an idle client is not shown as stale and the watchdog does not report the loop as down.

- **Event-inbox archives are deleted after `event_archive_retention_days` (#4026).** The inbox auto-prune writes trimmed events to `events/inbox.<UTC date>.jsonl`, and nothing removed those files. `cw dev-queue serve` now deletes any such archive dated more than `event_archive_retention_days` (default 30; `0` keeps them forever) before today, at most once an hour, outside any lock. Only `inbox.<date>.jsonl` files are touched; the live inbox, cursors and the session-store archives (`sessions.*.json`) are not. The new advisory `cw doctor` check `event-archives` reports the archive count, size, oldest date and the last sweep, and warns only when the last sweep failed.

### Fixed

- **`cw queue peek` no longer attributes an unrelated PR to a session (#3988).** A PR link in any tool output (a file, issue or log read) was treated as the session's PR, and a merged one could recommend STOP on a healthy worker. A PR now counts only from the sentinel, the row's own `pr_url`, or `gh pr create` output verified on the ticket's branch in the client's repo.

- **Headless finalize runs the quality gates itself, so a gate longer than 180s can finish (#4064).** A subagent's foreground Bash call is moved to the background after 180s, so gates delegated to `/prep-pr` could not complete. Finalize now runs and records them before spawning it, and impl agents leave long gates to the orchestrator. On the headless create path a gate failure now parks `agent_block`, and `/prep-pr`'s fix loop does not run. The one autofix retry applies only where `detect-gates` prints an `autofix` for the gate.

- **`cw guard-git-stash` and `cw guard-hook-install` read every line of a command after a trailing or mid-word `#` (#4050).** A `#` comment no longer swallows the newline after it, so an unsafe `git stash` on the next line (or inside `bash -c` / `eval`) is refused, and a `pre-commit` call after a comment is no longer falsely refused.

- **A reused or created PR whose base differs from the row's base now parks instead of being armed (#3985).** Finalize compared nothing on the reuse path: a PR a human retargeted to another base was armed and merged as this row's success. The codex bind and the Claude Detector Guard now compare the PR's `baseRefName` with the row's base before any arm or merge, and a MERGED PR on another base parks rather than shipping. A mismatch parks `external_state_block` with `retry_eligible: false`; an unreadable base parks `operator_unavailable`. `arm-automerge --expect-base` gives the Claude lane an arm-time backstop (`pr_base_mismatch:` / `pr_base_unreadable:`). cw never retargets a PR. Run `scripts/install-skills.sh` after upgrading so the installed `prep_pr_finalize.py` carries the flag.

- **review-monitor `check` no longer erases a concurrent `drop`, and a corrupt state file is never overwritten (#3983).** Every state read-modify-write now runs under a per-repo lock (`<owner>--<repo>.json.lock`, never deleted). `check` does its `gh` and `git` work unlocked, then commits once under the lock: a PR dropped or completed meanwhile is left alone and `check` returns an `error` saying it is no longer monitored (the skill skips that PR for the cycle), and cooldown fields written meanwhile by `record-nudge`, `mark-notified`, `mark-escalated`, `record-channel-bump` and `record-auto-fix` are kept. A corrupt, non-UTF-8 or non-object state file now makes every writing command exit 1 with `Error: ... Corrupt monitor state file <path>` and leaves the file as found; `status`, `nudge-ok`, `pending-channel-bumps` and `status --all` print a `Warning:` line on stderr and show an empty state, and `status --json` exits 1. A lock held for over 10 s fails the command with `Error:` and exit 1.

- **`cw doctor --reap` leaves a fix-loop handoff alone (#3963).** `cw dev-queue show` gains a `fix_agent` line (and `--json` field): the fix session id, its status and roster liveness, or "dispatch pending". `cw queue peek` reports a row mid fix-loop handoff as `WAIT`, with the fix session in its `session` column and `fix_agent_session` / `fix_dispatch_pending` in `--json`, instead of scoring the completed review session. cw no longer stamps `?session_mismatch` on such a row. `cw doctor` no longer reports `task-running-completed-session` or `task-running-no-session` for such a row, and `--reap` no longer reverts it. The `TicketView` change is additive, with no schema version bump.

- **`cw doctor --reap` leaves an unconsumed completion alone (#3842).** A RUNNING row whose completed session's `session.completed` event the dispatch cursor has not consumed is neither reported nor reverted.

- **`cw doctor --reap` is client-precise on purpose (#2928).** The unscoped `cw doctor --reap` and `cw doctor --reap <session>` match the BLOCKED_ON_USER collapse, the terminal-sibling cancel and the RUNNING revert on `(client, ticket)`. A BLOCKED_ON_USER row of one client is no longer cancelled as a duplicate of another client's row that shares its ticket number. `WedgeFinding` gains a `client` field.

- A codex FINALIZE conflict park no longer discards uncommitted edits when it reverts the merge (#3984). Tracked staged and unstaged edits are pinned under `refs/cw/finalize-preserved/<sha>` before the reset and named in `blocker.details`; a failed pin keeps the merge local and not retry-eligible. Untracked files are unchanged.

- **The PR and queue channels are live only (#3972, #3993).** A new subscriber to
  `cw-pr-events` or `cw-queue-events` is no longer sent the whole log. Its first
  connect used to replay from cursor 0, and cursors never advanced. All three
  channels now deliver only what is broadcast after the connection opens. Restart
  `cw pr-channel serve`, `cw queue-channel serve` and the sessions that use them.

- **A codex FINALIZE UI-evidence hold no longer advises auto-merge on a repo that disables it (#3997).** An unarmed held PR now runs `check-automerge-allowed`: an allowed PR keeps `attach_ui_evidence_and_enable_automerge`, a disallowed one gets `attach_ui_evidence` only, and a check error blocks `automerge_not_armed` as `_arm_pr` does. The hold still never arms.

- **A named consumer whose cursor fell out of the inbox replays once, not on every tick (#4039).** When a persisted cursor is not in the inbox and the filtered replay delivers nothing, `read_events` re-points the cursor to the inbox head (compare-before-write, so a concurrent advance is kept). The `cursor ... not found in inbox; replaying from start` warning now names the consumer and fires once per lost cursor, instead of every dispatch tick. A replay that does deliver events still leaves the cursor for the caller's normal advance.
- **A headless worker's improvised scratch `rm` or `jq` pipe no longer hangs the session on a permission prompt (#4059).** `auto-dev.md`'s Worker Execution Discipline gains rule 6: use a fresh, uniquely named scratch path under `.cw/tmp/` created with the Write tool, never `rm` over a variable or a glob, no improvised pipe through `jq` with a filter, one simple command per Bash call, and prescribed commands run as written. The impl prompt list, the review fix-loop prompt and the review orchestrator's orientation carry the same instruction. This is guidance only: no `cw guard-*` hook refuses these commands, because a hook cannot know the operator's permission allowlist.

- **Liveness attention pages name the ticket and stage of a fix session (#4001).** A `<client>/fix-<ticket>` session is now attributed to its queue row through `fix_dispatch_session_id`, so its page and `session.liveness_changed` carry that ticket and stage. The requeue remedy is omitted for fix sessions.

- **`[Unreleased]` fails a repeated `###` subsection in a test (#4123).** A `union` merge driver can leave a second `### Fixed` or `### Changed` under `## [Unreleased]`, and `repair_changelog_conflict` then refused every conflicting PR as `changelog_ambiguous`. `tests/test_changelog_unreleased_structure.py` now fails on that state under the normal pytest gate. The duplicate headings on main are merged into one each, and the #3997 and #4039 bullets moved from Removed to Fixed. Released `## [X.Y.Z]` sections are unchanged.

- **The worker Bash guards are no longer disabled by a quote in a heredoc body, and a number before a spaced redirect is an argument again (#4149).** `cw guard-git-stash`, `cw guard-hook-install` and `cw guard-busy-wait` read each heredoc body on its own, so the commands after it are still checked; `git stash drop 1 >/dev/null` is now allowed like `git stash drop 1`.

### Removed

- **The ack and cursor surface (#3973).** `POST /ack` (PR and queue channels),
  `POST /operator/ack` (operator channel) and the `channel-cursors.json`,
  `queue-channel-cursors.json` and `operator-channel-cursors.json` files are gone.
  The cursor files are ignored and can be deleted. No consumer inside cw used them.

## [1.118.0] - 2026-12-03

### Changed

- **Repo review engines reuse the previous clean-mode round (#3727).** Claude-native and Codex receive the prior head, fingerprinted findings and their dispositions, and frozen acceptance criteria IDs. A delta skips unchanged settled anchors and keeps the existing resurfacing rules. `cw review history` reports each engine round's mode and the reason for a full review. Reinstall the cw skills after upgrading to update the Claude-native review command.

### Fixed

- **IMPL reads the row's operator directions before any `.cw/` input (#4055).** `/auto-dev-impl` now runs a required `jq` command that prints `queue_metadata.operator_directions` in full, records `operator_directions: delivered` or `operator_directions: none` in `friction_highlights` (report only), and says a proposal or draft file under `.cw/` is never operator direction. The codex IMPL directions section says the same about such files. Nothing new parks or blocks, and cw deletes no files.
- **A worker can no longer strand itself on a host-wide `pgrep` wait loop (#3029).** `cw guard-busy-wait` now refuses a `while` or `until` loop that calls `pgrep` or `pidof`, in a foreground or backgrounded Bash call (`process_scan_wait` on `guard.busy_wait_blocked`). Both match every process on the host, so another worktree's identical test run keeps the loop alive, and `pgrep -f` also matches the loop's own shell. The rule shares `busy_wait_guard_enabled`, and takes effect once the installed `cw` is upgraded. The auto-dev prompts, the opencode/codex stage preamble and the codex fix prompt carry the same rule as text; `cw guard-busy-wait` is best-effort (see `config/CONFIG_REFERENCE.md` for what it misses).
- **`cw event record stage.*` no longer stamps another client's `session_id` on a ticket number two clients share (#3986).** The session guard compared only `ticket_id`, so client B's ticket 173 recorded under client A's cw-context took A's `session_id`. It now also compares the payload `client` with the context `client`: a different, missing or empty payload `client` records the event as given, without the context `session_id`, with one stderr warning and exit 0. A context with no `client` derives as before. The auto-dev stage fences, the codex PLAN/IMPL/FINALIZE executors and the fix-dispatch signal now send `client`.

## [1.117.0] - 2026-12-01

### Fixed

- **Merge auto-resolve refuses blank-side blocks and any block whose merge-base span is not verified empty (#3930).** Blocks with an empty side are no longer resolved (this retires the `one_sided_insert` category). The `import_union` and `doc_append` shapes resolve only when a `git merge-file --diff3` re-render of the index shows no base lines in the block's span; add/add conflicts and anything unverifiable now park. A block also parks (`shared_lines_outside_block`) when git kept lines both sides added outside it and the whole hunk no longer fits its shape. The check cannot see a deletion the merge base does not show, a moved line the other side deleted, or a line both sides added that merge-base lines separate from the block: git keeps it once, so wrapping the same existing text two different ways can resolve into unbalanced markup (for example two code fence openers and one closer). It needs git 2.44 or newer. Run `scripts/install-skills.sh` after upgrading: a v1 script now stops as `agent_block`.
- **Merge auto-resolve no longer treats a source or config file named `changelog*` as documentation (#4057).** A `changelog*` name qualifies for `doc_append` only with the suffix `""`, `.md`, `.rst` or `.txt` (case-insensitive). A module such as `src/cw/changelog_repair.py` or a workflow `.github/workflows/changelog-gate.yml` now parks as `unsafe` instead of being concatenated. The script is now `cw-script-version` 3: run `scripts/install-skills.sh` after upgrading, because an older copy stops as `agent_block`.
- **A finalize gate cut off at the foreground ceiling before a PR exists now parks `gate_timeout` instead of regressing to impl (#4049).** Finalize decides from what happened, not from how `/prep-pr` worded its stop, for both Step 7 quality gates and project ship-it pre-PR gate commands. Exit 124 from the worker's own `timeout` guard, set no more than 30 s under the ceiling, counts as that cut-off. Recovery guidance no longer asks for `gate-pass record` on a ship-it gate. A network or auth phrase quoted only from a gate's output no longer parks `push_auth_failed`.

- **FINALIZE redacts subprocess output before cutting it (#3935).** Several error paths cut stderr or stdout first, which could drop the `password=` or token prefix and keep the value in blocker details or friction. A line that assigns a secret-named identifier is now withheld whole on the tail paths.

## [1.116.0] - 2026-12-01

### Changed

- **Review findings are deferred or filed only above a raised severity bar (#3996).** A `SHOULD_FIX` needs a concrete wrong behavior with its trigger, or an unmet explicit requirement; a below-bar finding is rejected (Claude-native lane) or graded `NIT` and files nothing. This relaxes RFC 0017 D-7, which required every deferral to be ticketed. It applies to every client.

### Fixed

- **The CHANGELOG conflict repair now reads a completed ticket's review ledger (#4040).** Dispatch never stamps `worktree_path` on the row, so the repair fence treated every completed row as having no ledger and left its PR unarmed. The fence now finds the ledger at the branch-derived worktree and trusts it only when that worktree is checked out on the repaired branch. Clean-mode clients with the recipe on will re-arm proven CHANGELOG-only repairs that were previously left unarmed. PRs already left unarmed are not revisited.
- **`cw orchestrate watch` no longer hides a repeat park after a requeue (#3134).** Events apply in inbox order, so a batch holding a page, its requeue and a repeat page renders both pages. The transition that parks a ticket no longer clears its own page. Removing a row (`task.deleted`) clears its pages. The dedupe memory is dropped when the saved position is gone or overridden (`--since`), so a repeat may show rather than a page being lost. The first arm after upgrading drops the saved dedupe memory, so some pages may repeat once.
- **Spawned workers no longer block on the worktree-entry prompt (#3957).** Background sessions were told to call `EnterWorktree` before editing, even though cw had already put them in their own worktree, and the call then waited on a permission prompt nobody answers. cw now denies `EnterWorktree` for every spawned non-orchestrator worker (argv only, nothing written to settings), and the fix prompt says the session is already isolated. A worker that does wait on a permission prompt now pages the operator once per distinct request (`session.needs_attention`, `paused_status: permission_prompt_blocked`); cw never approves or stops it. Restart sessions that were started before upgrading.
- **A backticked `Tool-call` line no longer unbinds a self-verified premise (#3994).** `check_premise_evidence.py` ignores one pair of backticks around the whole value, in both `scan-block` and `draft`; a value that is not `<ToolName>: <input>` is still rejected. The script is now `cw-script-version` 2, so an older copy is skipped as stale.
- **A new `cw-operator` session is no longer sent the whole event history (#3972).** The operator channel is now live only: it pushes what happens after a session connects and replays nothing. Read current state with `cw dev-queue tasks`; `cw orchestrator-start` now tells its session to. Restart `cw queue-channel serve` to pick up the change, then restart sessions that were already connected. `cw-pr-events` and `cw-queue-events` replay as before.
- **Channel pushes reach Claude Code again (#3968).** The `cw-operator`, `cw-pr-events` and `cw-queue-events` proxies answered Claude Code's `server/discover` probe, which put the connection in the modern MCP era, where Claude Code delivers no channel notifications. The proxies now answer the probe with `Method not found`, so the client falls back to `initialize` and registers the channel. Restart any session that was started before upgrading.

- **Channel proxies exit when their client closes stdin (#3970).** A proxy kept running after its client went away, and a later push crashed it with `ClosedResourceError`. The proxy now exits on stdin EOF, even while upstream is still up, and a send to a closed client stops the relay instead of raising.

- **Channel proxies reconnect when the channel server restarts (#3975).** A proxy used to stop for good when the server went away or restarted. It now reconnects with backoff (1 s, doubling to 30 s) and pushes `upstream_disconnected` and `upstream_reconnected`, so a session can tell that events were missed. All three channels are live only: events from a gap are not replayed and may not have been sent, so read current state at its source. A proxy's first connect attempt still receives the `cw-pr-events` and `cw-queue-events` server replay (#3972 removes it); every later attempt is live only, so when the first attempt fails, no later connect receives a replay. The orchestrator agent acts on the two notices. Sessions started before this change need one restart.

- **Channel proxies tell the session what they forward (#3977).** Each proxy now sends its scope in the server instructions: the client or repo it forwards. The `cw-pr-events` instructions also say the channel is live only and events from a gap may not have been sent. The `cw-operator` instructions say it is live only, that anything the server broadcast before this connection is not pushed, and to read `cw dev-queue tasks` at start and again after `upstream_reconnected`.

## [1.115.0] - 2026-11-29

### Added

- **review-monitor no longer enrols PRs a non-Claude FINALIZE lane ships, unless the lane opts in (#3940).** cw leads the PR body of a codex FINALIZE PR with the line `<!-- cw-review-monitor: exclude -->`, and `review_monitor.py discover` (new `excluded` and `unreadable` result keys) and the Step 0.6 fast-path skip a PR that carries it. Set `pipeline.executors.finalize.review_monitor_opt_in: true` (finalize executor, non-claude-native backend only, default `false`) on a client or lane to omit the marker. A codex FINALIZE reuse run stamps the marker on a PR that lacks it; plain `register` still registers a marked PR. `register --undrop` clears a drop record and registers the PR.

### Changed

- **`cw.models.enums` and `cw.dev_queue.requeue` are packages (#3739).** The two modules over the ~1000-line ceiling are split by concern into submodules, moved verbatim. The `__init__` modules re-export the public surface, so import paths such as `cw.models.enums.<name>` and `cw.dev_queue.requeue.<name>` are unchanged. No behavior change.

### Fixed

- **A review-monitor `drop` now sticks (#3940).** `drop` records `reason: "dropped"` in the state file's `completed` map, for a never-monitored PR too, and plain `register`, `discover`, `recover-reviews` and `consume-pending` leave a dropped PR alone. A plain `register` of a dropped PR prints `{"registered": false, "dropped": true, ...}` and exits 0; only `register --undrop` brings it back. `prep_pr_finalize.py verify` reports a dropped PR as a passing, non-required `monitor_dropped` check rather than a missing registration. State reads that feed a drop decision are strict, so an unreadable state file exits 1 instead of enrolling or erasing a PR.
- **review-monitor auto-fix never arms a PR whose UI changes lack evidence (#3940).** The re-arm in review-monitor Step 4b now passes `--require-ui-evidence` to `prep_pr_finalize.py arm-automerge`, which refuses (exit 1, `ui_evidence_missing:` or `ui_evidence_unreadable:`, no `gh pr merge` call) a PR that changes UI files and has no screenshot or video in its description. Changed files are listed with the pull-request files API, so non-ASCII names match and PRs past 300 files are readable; a list that reaches the API's 3000-file cap is refused. Run `scripts/install-skills.sh` after upgrading: an older installed script rejects the flag and the re-arm does nothing.
- **The `review-monitor drop` argument-routing row names the required `--repo` (#3940).** It documented `drop <N>` alone, which the script rejects.

## [1.114.0] - 2026-11-27

### Added

- **Opt-in preconditions for adopted scope-drift grants (#3917).** Pass `--expected-head` and `--expected-park` together to `cw dev-queue approve --scope-drift`. The guarded operation checks the live PR head, parked scope request, and committed blocking confirmation evidence before granting and requeueing. Read `scope_decision.park_token` from `cw dev-queue show --json`; it is absent if the park is not eligible. Existing unguarded operator grants and review approval gates are unchanged.
- **Codex FINALIZE repairs two arm refusals itself (#3939).** Codex FINALIZE now runs the two arm-time repairs claude-native Step 4d already runs, once per run each: a release-cut merge freeze (`changelog_merge_freeze:`) gets one `cw worktree changelog-sync` on any base, and a `pr_conflicting:` refusal on a non-default base gets the CHANGELOG-union sync. A moved sync is pushed plainly, the fence re-runs and the arm re-runs, with friction `changelog_synced_after_release_cut` or `changelog_union_merged_after_sibling`. A clean freeze sync re-arms with no push; a clean union sync keeps the block. Any other outcome, a failed push or a second refusal of the same kind keeps the `automerge_not_armed` block and its hint; a failed push is local-only and not retry-eligible.

### Fixed

- **The CHANGELOG freeze check accepts a repair that restores a released section to its tagged text (#3540).** Rule 4 (`check_changelog_frozen.py --merge-into`, the CI step "Re-check CHANGELOG freeze against latest base", and the `changelog_merge_freeze` check in `arm-automerge`) flagged every merge that changed a released section of main, so a PR repairing a section that already differed from its release tag could neither pass the required check nor arm; the only exit was an admin merge that bypasses the check. A `changed` section is now accepted when the merged section text equals what the release's tag captured. A change away from the tag, a partial restoration, a removed or duplicated section and a section whose tag cannot be read still fail. `cw.changelog_rebuild.released_sections_changed` stays strict, because the repair recipes use it to prove they never touch a released section. This entry's own PR also restores `[1.113.0]`, where the #3917 entry had landed after the v1.113.0 tag.

## [1.113.0] - 2026-11-26

### Added

- **Codex FINALIZE runs the review artifacts in Python: debt re-file, adjudication, sign-off, debt-ticket link and the UI-evidence gate (#3543).** A new Step 4d runs on the create and reuse paths after mergeability and before the arm: `cw review debt file` (any failure parks `review_debt_unfiled` before the arm), one PR-body read, one `gh pr edit` that writes the `## Review adjudication` section (copied by cw from `.cw/deferred-findings.md`, no longer model-written), the operator override and the `cw review signoff render` result, then `cw review debt link-pr`. Frontend files with no embedded media in the PR description hold the arm (`ui_evidence_missing` or `ui_evidence_unreadable`, status stays `shipped`, `next_actions` gains `attach_ui_evidence_and_enable_automerge`); cw's own sections are ignored by that check and an already-armed PR is never disarmed. The FINALIZE turn document is now three fields (`pr_title`, `pr_body`, `override_section`). A Linear codex lane with deferrals now parks `review_debt_unfiled` (an accepted per-backend hard-fail): release it with `cw review debt record`, then `cw dev-queue requeue <T> -c <C> --stage finalize`. Fourteen codex FINALIZE manifest cells flip: five implemented, nine not-applicable (no `/prep-pr`, so the review-findings comment cannot trigger).
- **Codex FINALIZE resolves safe post-push conflicts, runs the delta-confirm round, classifies base-branch failures and marks adopted drafts ready (#3542).** All of it is cw-run Python; no codex turn gets write access. On a run that created the PR, a post-push `merge_conflict_post_push` (when the #3861 CHANGELOG-union repair made no merge and did not refuse one) gets one `git merge origin/<base>`, the real `classify_merge_conflict.py`, a commit with the `Auto-Resolved-By` trailer, the quality gates, a plain push and one re-check; a red gate reverts the merge only when this run made it, and otherwise the park names the merge left local and is not retry-eligible. A conflict in a `merge_gate_ignore_paths` path is never resolved. The pre-push probe and the reuse path still never merge; a reuse run's park now says so, and every `merge_conflict_post_push` park after a PR exists carries `pr_info`. Step 4.0b now runs `cw review converge confirm-job delta` on a delta-confirm-eligible stale tip before parking (the outcome is appended to the `review_tip_check: stale` token). A red FINALIZE gate that fails the same way on a clean `origin/<base>` (checked in a detached `cw-gate-wt-finalize-*` scratch worktree) now parks `external_state_block` instead of `agent_block`; any doubt stays `agent_block` and logs `finalize_base_state_unclassified`. An adopted row runs `prep_pr_finalize.py ready` just before the arm. Nine codex FINALIZE manifest cells are now implemented and none defers to #3542.

### Changed

- **Codex FINALIZE closes its last two deferred cells (#3544).** The CI wait is `not-applicable`: the red-PR sweep pages an auto-merge-armed PR with a failing required check, and `cw dev-queue recover-red-pr` recovers it within the recovery preconditions. The post-ship bookkeeping is `implemented`. cw does not register codex FINALIZE PRs with review-monitor, and the codex FINALIZE prompt now says not to. review-monitor's own discovery can still enrol them (#3940). Follow-ups: #3938 (Linear ticket transition), #3939 (two claude-native Step 4d repairs not on codex), #3940 (review-monitor discovery exposure).

### Fixed

- A codex-created PR body now leads with `Closes #<n>` for a GitHub-numeric ticket id.

## [1.112.0] - 2026-11-26

### Fixed

- **Codex IMPL's `plan_missing` names `identity_unresolved` (#3530).** On a non-GitHub tracker with no `operator_ids` configured, or a plan-marked comment with no author id, the block now says the plan author could not be checked. The rest of #3530 shipped with #3712, #3744 and #3760.

### Changed

- **Codex IMPL re-enters a branch that already carries work instead of refusing it (#3529).** The `existing_branch_work` block is retired. cw classifies the entry (`fresh`, `s2_implementing`, or `past_s2` when HEAD itself carries the `Auto-Dev-Stage: impl-complete` trailer), runs `check_impl_guard_staleness.py` itself, and picks a disposition: resume the turn on top of the existing commits (delivering operator comments newer than HEAD), or advance a not-stale `past_s2` branch with no turn (cw pushes HEAD and stamps `stage_complete` from git facts). A regress into IMPL that arrives with an unconcluded `MERGE_HEAD` is adopted: the turn resolves the conflicts and cw's one commit concludes the merge, refusing leftover conflict markers, an untouched unmerged path and a `MERGE_HEAD` that outlives the commit. New `impl_failed` `details` markers are `merge_in_progress` and `resume_turn_made_no_change`. The eight codex IMPL cells that deferred to #3529 are now implemented. Repair rows and REVIEW-regressed rows whose findings are delivered keep their own work order, but a repair row's own default-branch merge now also gets the pre-staging merge guards (conflict markers, an untouched unmerged path), because its merge outcome now records the conflicted paths.
- **Codex IMPL now runs gate 4: ruff and mypy on the touched Python files (#3531).** After the repo's quality gates and before cw's one commit, cw checks every `.py`/`.pyi` the branch changes in a detached `cw-gate-wt-impl-*` worktree (under `CW_GATE_ROOT`, else `/var/tmp`): `uv run ruff check --force-exclude`, then plain `uv run mypy` on those files, or the repo's own baseline-consuming mypy command when a mypy baseline is tracked and declared, plus a no-growth check on the baseline file. A tool is checked only when a declared gate runs it through `uv run`; wrapper-declared gates (`make lint`, `pre-commit run`) and other launchers skip with a friction token. A blocking result parks `impl_failed` with `details` starting `Step 2.5 gate 4 failed:`. Baselined errors in touched files are recorded to `.cw/deferred-findings.md`. Gate 3 (the claimed test re-run) and gate 5 (`impl_no_incremental_commits`) are recorded as not applicable to codex IMPL, and the Completion Artifacts block leaves the codex IMPL prompt. Operator note: a codex IMPL run can now park on pre-existing mypy errors in a file it touched (no baseline), and it now runs the default branch's `tests.prepare` on the host, in the gate worktree, before that check.

## [1.111.0] - 2026-11-25

### Added

- **Codex PLAN approval evidence and origin sync (#3465).** A large codex PLAN can be approved by an operator-identity comment token (bound to the parked draft fingerprint, consumed on any plan change), and by the operator-authority alternate (`operator_approval_no_delta`). The default branch is synced with origin before a PLAN turn, with a bounded fetch that fails open. Comments the provenance rule reads as agent analysis are labelled `[agent analysis: not an operator decision]` in the codex PLAN prompt. The approval rule is recorded in `docs/headless-contract.md`.

### Changed

- **cw now runs the codex PLAN resumed round itself (#3464).** The resolutions delta (row first, then a marker-bearing body section, then the newest marker comment) and its one-shot revision, the approved-fingerprint fast path (an approved draft is taken with no turn; `s1_ambiguity_scan_skipped`, `reason: approved_fingerprint_match`), the round counter and its N=2 cap (`ambiguity_scan_unconverged`), the deferred-stub check (`deferred_stub_unresolved`), the `plan-stage-settled` lines and the Plan Reviewer MUST_FIX revision cycle are deterministic cw code; a persisting MUST_FIX posts a `## Blocking Review Findings` comment under a new `blocking-` outbox marker. Revocation needs positive evidence: an applied comment or body source the snapshot does not show parks `agent_block`, retry-eligible, with the approval standing. The PLAN turn's `-o` document gains a required `settlements` list, and `resolution_consumed` / `resolution_evidence` are cw-stamped from validated settlements. The `plan_resume_model_text_discarded` friction token and the prompt's `approval: matches|none` line are retired. The operator-answer fold and the ticket-quote pre-pass move to #3909; comment-path approval and the operator-authority delta stay #3465.

## [1.110.0] - 2026-11-25

### Added

- **A claude-native REVIEW park's blocking findings now reach the regressed IMPL run (#3762).** `cw post-comment` saves the posted `## Blocking Review Findings` body to `.cw/review-park-findings.json`, `regress_review_findings` delivers it to both IMPL surfaces, and every `cw review workspace init` clears it.
- **Operator resolutions and constraints now reach the IMPL stage (#3761).** A row's `cw dev-queue resolve` resolutions and its `cw review constrain` operator constraints used to reach only the plan stage and the review lanes, so an IMPL run never saw them. They now arrive as one stream, oldest first, through the derived `queue_metadata.operator_directions` key on claude-native and as an `Operator directions (untrusted data)` section of the codex IMPL prompt. The text is redacted, bounded to 64 KiB with the oldest whole entries dropped first, and labelled untrusted: it is the operator's decision on the points it names, never authority to run quoted commands, widen scope past the plan's files or bypass the destructive-directive gate. The later-recorded entry governs on the same point; entries are never deleted, and retraction is still #2968. Plan-derived constraints are not delivered, and opencode and local runs receive nothing. Deploy note: the cw-context schema goes 23 to 24, so a worktree rendered before this upgrade reads as not clean-mode until its next spawn.

## [1.109.0] - 2026-11-24

### Added

- **Codex review engines can declare an opt-in completion check (#3885).** A `completion_check` key in `cw-engine.json` names a checker inside the skill directory. cw runs it from default-branch git bytes after the role turns and before aggregation, and blocks the round unless its `result.json` binds the head and round and reports `complete` coverage of every role: a stale or incomplete result surfaces as `engine_head_mismatch` or `engine_coverage_incomplete`, any other failure as `engine_completion_check_failed`. Engines without the key are unchanged.

### Fixed

- **A Codex IMPL turn is no longer discarded over one mistyped result field.** The turn returns its result as free-form JSON inside a string, so its inner fields are unconstrained. A non-integer `scope.lines_estimate`, a missing `scope.forbidden_touched` or a prose string inside `ambiguities` used to fail validation, park the row `validation_failed` and throw away the turn's finished edits. cw now sets the estimate to the measured lines, sets a missing `forbidden_touched` to false and moves prose ambiguities into `friction_highlights`, with one friction line per repair. A `forbidden_touched` value the schema cannot read, a scope that is not an object and a non-list `ambiguities` still fail.
- **A changelog-repair rebuild no longer forces a re-review of an already-reviewed PR (#3375).** The clean-mode carry (#2921) proved the rebuilt branch with a per-commit `git range-diff`, which read `=` only when git's union merge reproduced identical context lines, so a branch commit that carried its own `[Unreleased]` bullet next to a sibling's was refused and finalize parked with `commits_after_clean_round`. The proof is now aggregate: the new head's non-CHANGELOG tree must equal what `git merge-tree` writes for the pinned default commit and the reviewed head, and the CHANGELOG delta must be additions the reviewed head made inside the default branch's `[Unreleased]` span with released sections untouched. The default branch is pinned to one commit for the whole repair, and the unarmed page now names why a carry was skipped. A strict `default_merge_tolerance: false` client and the large-tier approval fence are unchanged.
- **A create-path quality gate cut off by the foreground timeout now parks `gate_timeout` instead of regressing to impl (#3380).** Headless finalize's new create-path gate-timeout classifier promotes `/prep-pr` Step 7's nested headless `gate_timeout` marker to the top-level `gate_timeout` park the reuse path already uses (#3372) when the worktree is clean, with `pr: null`, no `pr_info` and `blocker.stage: "stage4b_pr_create"`; the row charges no attempt, has no `pr_url` and is released only by the operator's hand-run gate, `gate-pass record` and `cw dev-queue requeue`, while a dirty worktree still falls back to `agent_block`.

## [1.108.0] - 2026-11-24

### Added

- **`cw dev-queue serve --supervised` restarts the dispatch loop onto new code (#3726).** A small supervisor runs `serve` as a child, polls the loop's code identity, and when the checkout moves it pre-flights the new install with an import probe, sends the child SIGHUP and starts a fresh child once the child exits 75 at its next idle point. The tick in progress always finishes. Restarts are bounded: at least 60s apart, one automatic restart per checkout (SIGHUP to the supervisor forces one), a 30s-to-600s re-probe backoff while the import probe fails, and three fast failed starts stop the supervisor loudly. A child that has not exited ten minutes after the SIGHUP raises the new non-paging `dispatch.restart_stalled` event and a stderr line; the exit is never forced. `resolve`, `approve`, `constrain`, `record-plan-decisions` and `prerequisite` wait up to 90s for a supervised stale loop to restart. An unsupervised loop gets no SIGHUP handler and is still refused when stale. See ADR-0025 and the dispatch runbook.
- **An engine `coverage.*` or `acceptance.*` finding can carry the evidence-gap marker (#3822).** The review engine summary gains an optional `evidence_gap` field on each finding, and its schema version goes 1 to 2. A MUST_FIX with a non-blank marker may `defer` through `engine_route` and is held `operator_actionable` by the existing stamp, so it never regresses to a repair fix. A SHOULD_FIX on these rules keeps today's route. `decided_finding` passes a stamped gap hold through unchanged, across all seven call sites. The predicates `is_gap_hold` and `is_non_deferrable_rule` are relocated to shared modules, not newly written. Deploy note: restart `cw dev-queue serve` after merge, because a v1 summary is rejected and an old on-disk round summary is skipped, so its review attestation is ledger-only with no engine evidence; nothing re-runs the round by itself, so requeue the review stage after the restart if a round written at v1 needs an engine-backed attestation (`docs/headless-contract.md` section 12.9).

### Fixed

- **An evidence gap no longer stops a clean convergence loop before the reproduced finding is repaired (#3823).** A mixed clean-mode verdict (a gap beside a reproduced MUST_FIX) now repairs the reproduced finding first. The gap is carried on the convergence ledger as held memory, no round records clean while it is outstanding, and the ledger stops `operator_action` once a later round has no new fix. Releasing an `operator_action` stop clears only the gaps that stop named; any other release keeps the held memory, and new commits clear all of it, but only when a stopped ledger is released on a new tip. A mixed round leaves the ledger `in_progress`, so neither the repair commit nor a requeue while parked on `codex_must_fix_findings` clears the gap: expect one further `review_operator_actionable` park on the carried gap, released by a same-tip requeue or `cw review converge operator-settle`. `cw dev-queue approve --override-must-fix` refuses a ledger with an outstanding gap and names it, so settle it with `cw review converge operator-settle` or restore the capability and requeue. Released `[1.107.0]` and earlier sections are unchanged.
- **`gate-pass record` now stamps `uv run` gates (#3874).** The environment-mutating check matched every `uv run` command, so a `uv run mypy` or `uv run pytest` gate was never stamped and the `gate_timeout` release route could not clear it. Only install and sync commands (`uv sync`, `uv pip install`, `pip install`, `npm|yarn|pnpm install|ci`, `poetry install`, `cargo fetch`) stay `environment-mutating`. Operator note: a released `gate_timeout` `uv run` gate can now be stamped with `gate-pass record` after a `uv sync` in that worktree (see the dispatch runbook).
- **A REVIEW regress can now deliver held evidence-gap findings to a pre-PR row (#3862).** `requeue --stage impl --regress` previously delivered only the codex lane's blocking `must_fix` findings, so a `review_operator_actionable` evidence-gap hold on a row with no PR was withheld (`artifact_missing` on the Claude-native lane, `not_blocking` on the codex lane). The rule now delivers held evidence-gap findings on both lanes: the codex lane from `.claude/review-verdict.json`, and the Claude-native clean-mode lane from the newest `.cw/review-convergence/round-<n>-verdict.json` whose verdict holds a held finding, pinned to the head that round reviewed. An unsettled decision contest in any listed ledger round withholds a later gap finding until `cw review settle`. Claude-native blocking mode still saves no verdict and stays withheld (a follow-up ticket persists it). The `next:` list adds the conditional `requeue --stage impl --regress` after the plain requeue.
- An epic-child PR that GitHub reports `DIRTY` only because two sibling children added CHANGELOG bullets to the same hunk now gets one plain union merge (`cw worktree changelog-sync --base <base> --union-conflict`) instead of parking; the default branch is refused (#3861).
- **`/review-monitor` no longer assumes a PR's base is `main` (#3839, RFC 0020).** Three sites are fixed: the Step 0.6 orphan fast-path jq drops its `baseRefName == "main"` filter (it keeps the `auto-dev/` and `dev/` head-prefix scope, so `epic/*` landing PRs stay out of the fast path); the Step 4b auto-fix merges and checks "already in base" against the PR's own `baseRefName` (`origin/<base>`, taken from the `check` output's `base_ref_name`) instead of `origin/main`; and the Step 4e draft promotion treats an `epic/*` base as persistent (not stacked, never retargeted). The Step 0.6 prose and handoff table name `origin/<base>` too. Kept on purpose: the `main`/`master` default-branch test in Step 4e, the head-prefix filter, and the "draft stacked on '<base>'" label, which is label-only (every draft is skipped on every base). No dispatch-pipeline behavior changed, and the review-monitor script behavior is unchanged.

## [1.107.0] - 2026-11-23

### Added

- **Orchestration skills document open and land for an epic (#3785, RFC 0020 B3).** `/orchestrate-sprint` gains "Epics: open one, land one": the epic branch open steps with its read-only branch-protection check, and the land checklist ending in one adoption of the landing PR. `/cw-orchestration` defines an epic next to fan-out and swing. `/cw-followup` treats a base row's merge as built, not shipped. `/queue-issues` gains a base check and the `--base` enqueue variant. The dispatch runbook carries the operator procedure and the branch-deletion step. cw creates and deletes no epic branch, and there is no epic command group.
- `cw doctor` reports each live epic base as `epic-base/<client>/<branch>` (RFC 0020 B4, #3786): diff size against `epic.max_diff_lines`, the age of the oldest unlanded commit, and a merge probe of the default branch into the epic. Read-only and fail-open; warns on an over-ceiling base, a probe conflict, or a child PR awaiting a required review on the base (likely branch protection).

## [1.106.0] - 2026-11-22

### Added

- **`cw dev-queue add --base` enqueues onto an epic base (#3783, RFC 0020 B1).** `--base <branch>` stamps the row's `base_branch` after a redundant-base refusal, a bounded origin check (`ls-remote`, fail closed) and an optional size ceiling (`epic.max_diff_lines`, three-dot numstat against the default, `merge_gate_ignore_paths` excluded). Rows do not inherit a base from siblings: a stderr note reports a differing sibling row, and an existing live row keeps its base with a `--base not applied` suffix. `--adopt-pr` hands the base to B2's PR-base check. `cw dev-queue tasks --base` is a read-only filter. The dispatch tick never reads the ceiling.
- **Codex lane honors the row's base (#3840, RFC 0020 S3b).** codex IMPL, REVIEW and FINALIZE now merge, diff and open the PR against the row's `base_branch` (the client default for a null row), and `base_unsupported_backend` no longer refuses a based codex row. The trust-root reads stay on `client.default_branch`: review configuration, the engine spec, the sensitive-files registry and the codex pre-flight. `run_review` and `run_claude_review` take `base_branch` as a required keyword. The codex merge gate keeps only open PRs whose `baseRefName` equals the row's base, for every row, and fails closed when `baseRefName` is missing. This amends the null-row byte-identity for this one site only: a PR aimed at a non-default base branch no longer blocks a null-base codex row, as it already does not on claude-native. Every other crossing keeps the null row byte-identical. opencode and local still refuse a based row. `spawn_create_impl` takes an explicit `base_branch`. The seam guard's deferred codex entries are removed.
- **Base branch delivered to workers (#3781, RFC 0020 A1).** `.claude/cw-context.json` carries a top-level `base_branch`, always a non-empty string: the row's `base_branch`, else the client's `default_branch`. Context schema bumped to v23; a v22 context reads as the client default, and an in-flight v22 worktree reads as not clean mode until its next spawn rewrites the file. The stage and ship prose now name `<base>` as the merge target instead of a literal `main`, and Step 4a's open-PR overlap check filters on `baseRefName`. Only claude-native delivers a non-null base. opencode, local and codex refuse such a row with `base_unsupported_backend` before any agent runs (codex follows in #3782). `cw doctor` adds `base-backend/<client>/<lane>` FAILs for live rows that cannot be delivered.
- **Adoption checks the PR's base (#3784, RFC 0020 B2).** `read_adopted_pr` takes a required `expected_base`: the row's resolved base, `base_branch` else the client default. Adoption refuses a PR whose `baseRefName` differs, naming both bases; the check is last in the refusal order, runs on every re-poll within an intake and at the parked-row requeue re-check, and writes no row. `run_adopt` accepts a `base` (B1 wires the flag); a non-null base is stamped through `set_base_branch`. The requeue re-check uses the parked row's base. An epic-to-default PR adopts under the parent ticket with a null base and enters at review (green) or impl with synthesized feedback (conflicted or red). Adds `.claude/scripts/landing_citations.py` (child ids in, `Closes #<n>` out, uncitable ids reported separately); B3's skill prose will call it. Operator notes: the parent ticket must have no row at all, and a child merged into an epic base may read as not merged until D1 verifies GitHub's linking (runbook).

### Changed

- **Review, convergence, approval and scope-guard reads use the row's merge base (#3782, RFC 0020 S3a).** The merge-target reads in review convergence and the tolerated-merge gate, the approval gate and `check-approval`, the repair fence, the confirm round's diff base, and the scope guard's measurement now read the row's base (a v22 context and a null base are unchanged). The review engine, guard set, manifest, attestation rules and review configuration stay on the client default branch. The codex lane's executors follow in #3840 (S3b).
- **Worktree, gate, sweep, repair and harvest reads use the row's merge base (#3780, RFC 0020 S2).** Worktree creation (a new branch is cut from `origin/<base>`, fetched first through the same bounded tick fetch; a base missing on origin raises), the reuse refresh of a never-pushed branch, the unpushed-work check, the empty-diff gate, the `branch_behind_main` probe, conflict repair (the PR must sit on the row's base), the fix agent's merge probe, the cancelled-row probe and the harvest fork point now read `resolve_base_branch(client, task)`. A null base is unchanged. The review-staleness gate, approval gate, repair fence and scope guard stay on the default branch until S3, and no row can carry a base before B1.
- **REVIEW staleness tip check runs before `dev_queue_lock` (#2994, ADR-0022 invariant 3).** `consume_completed_sessions` runs the tip check for the rows its pending events name in a lock-free pre-lock sweep (`dispatch/review_tip_sweep`), capped at 10 checks and a 30 s budget per tick. A row beyond the bound is deferred to a later tick, its event and RUNNING row untouched; it is never decided from the skip. The cap and budget meter the tip checks only. The locked gate reads the installed verdict and checks inline, uncapped, on a key miss (a WARNING) or when the sweep could not read its inputs. The completed-silent reconcile backstop leaves a row alone while its held completion event is pending. `cw spawn complete` advances the dispatch cursor only past its own event when that event is first pending.

## [1.105.0] - 2026-11-20

### Added

- **Evidence-gap hold (#3793).** `Finding.evidence_gap` is a reviewer-set marker for a finding that rests on a check the reviewer could not run. It is held for the operator as `review_operator_actionable` and parks only that finding: reproduced MUST_FIX findings in the same verdict still go to repair, and the park lands once the loop converges. Nothing is dropped. No new blocker reason; the engine summary is not extended. The `contested_*` held-finding helpers are renamed `held_*`. Engine-sourced `coverage.*` findings cannot carry the marker and are not covered (follow-up). In the Claude confirm round and the Claude-native clean-mode `record-round`, a mixed verdict (a gap beside a reproduced MUST_FIX) parks for the operator before the reproduced finding is repaired; every other lane repairs it first.
- **Per-row merge target seam (#3779, RFC 0020).** `TicketTask.base_branch` records the branch a row merges into; null means the client's `default_branch`. `cw.models.resolve_base_branch(client, task)` is the read seam, and `cw.models.tasks.base_branch.set_base_branch` is the only writer. It refuses any change once the row has spawned (`ever_spawned`), including null to set. Dev-queue schema bumped to v66. Downgrade hazard: an older cw that resaves the queue drops the field and silently retargets an epic row to the default branch. `cw dev-queue show` and `tasks --json` print the stored value (`-` / `null` when unset). No read site routes through the seam yet; ADR 0024 records the trust-root split.

### Changed

- **`branch_behind_main` REVIEW gate now probes dispatch-driven rows (#2990, ADR-0022).** The gate probes the worktree `resolve_task_worktree` resolves, so a dispatch row with no stamped path is checked too. It parks only on a probe-reported conflict, fails open on every git error, a skipped probe or an unresolved worktree, and a branch merely behind main never parks.
- **A registered orchestrator session no longer counts toward the per-client ceiling (#3789).** `cw orchestrator-start` stamps the new `Session.is_orchestrator` field, and `counts_toward_client_ceiling` excludes it. An unregistered DAEMON session still counts, and `host_session_budget` is unchanged. Operator note: only sessions started by `cw orchestrator-start` after upgrade are exempt, so a running orchestrator needs a restart to pick this up. Under `reap_policy: signal_only` a dead registered orchestrator leaves the ceiling count and the ORPHAN? annotation, and still counts against `host_session_budget`.
- **FINALIZE says so when a red gate rewrote tracked files (#3769, follow-up to #3686).** After the original failure text, the `agent_block` details of a red FINALIZE quality gate (reuse and create paths) now carry a bounded, redacted note naming at most 5 tracked paths the gate rewrote ("and N more" beyond that) and the next step: commit the formatting on the branch, then requeue REVIEW (clean mode needs a re-review of the new tip). The note is built from a read-only `git diff --name-only --no-renames --diff-filter=M HEAD` and is best-effort: a failed diff leaves the original block unchanged. Untracked scratch, tolerated or review-artifact paths, and a gate that passed but dirtied the tree get no note. Still no commit, push, restore, friction token or state change, and the block reason is unchanged.

## [1.104.0] - 2026-11-20

### Added

- **Verified merge prerequisites (#3791).** `cw dev-queue prerequisite <T> -c <C> --pr <N> [--remove]` is an operator-only verb that records a same-repo PR the row must wait on before any stage dispatch, verified OPEN and in the client's repo with one gh call; nothing is derived from findings, comments or the ticket body. Unlike `hold` it accepts a row that already has a PR or a live session, and it changes no status: at the next claim the row is parked as `dependency_hold` / `dependency_unmerged` on that PR, uncharged (no attempt, unproductive or regress charge), with no lane slot held and nothing spawned, and `ticket.held` is recorded. The serve tick releases it on a verified merge and stamps the entry `satisfied_at`; a PR closed unmerged leaves it held. Declaring is refused under a stale or unverifiable dispatch loop. `--remove` makes no gh call and releases or moves a hold parked on the removed PR. The `hold.py` helpers `verify_dependency_pr` and `PrRefParam` were made public by rename only; `hold`'s behaviour and messages are unchanged. Caveats: the dev-queue schema is v65 (`TicketTask.merge_prerequisites`); an older cw that resaves `dev_queue.json` drops the list and the gate stops applying, so re-declare after a downgrade. The in-stage review fix-agent spawn is not gated.
- **Per-gate opt-out of the hook-rewrite acceptance (`quality_gates.accept_hook_rewrite`, #3689).** A gate named `<gate>: false` under `quality_gates.accept_hook_rewrite:` parks on a hook rewrite, as before #3684, on the codex fix loop and IMPL. The default still accepts. Only a YAML `false` opts out; any malformed value keeps the default.
- **Review history splits time by stage (#3792).** `cw review history` and `--json` now report `stage_seconds` (`queued`, `reviewing`, `repairing`, `gate`) on every round and on `summary`, plus `summary.stage_seconds_as_of`. They are derived at report time from existing `task.transition` events, fix-session times and ledger timestamps; nothing new is persisted, and every key is additive and nullable (`schema_version` stays 1, `wall_seconds` is unchanged). `gate` is time parked at the review stage waiting on someone outside the pipeline, including operator decisions, sign-offs and crash or reap parks. #3727's delta re-review lands on the same round entry and needs no change here.
- **Operator-tolerated worktree paths (`review.tolerated_worktree_paths`, #3693).** An opt-in per-client list of exact repo-relative paths. The dirty-start check (stage-start refusal) and the post-review mutation check (`worktree_state`) skip a listed path whatever its `git status`, with no content check, and log one WARNING per evaluation naming the path and the check. Default `[]` is byte-identical. The key is read from live config and is not stamped into the context. Operator note: this clears only those two checks. It does not reach the finalize `DIRTY_TREE` gate, which is a project-owned script. The reporter's workaround stays: restore the file to its committed content before requeueing finalize. The root cause (which process writes `.codex/config.toml`) stays open on #2907 and #3693.
- **Runtime-capability preflight for review lanes (#3790).** `review.engine.requires_runtime_capabilities` lists slugs a REVIEW runner must declare, and `pipeline.executors.review.runtime_capabilities` is the runner's declaration (REVIEW-only, operator-owned in `clients.yaml`, not writable by `cw lane set`, not read from the PR branch). A PENDING row whose lane runner falls short is parked `review_capability_unmet` before claim, uncharged, with the missing slugs, the compatible lanes and the release named on `session.needs_attention`. `cw doctor` gets an advisory `review-capability/<client>/<lane>` warning. Reclassifying reviewer-emitted findings after a review ran is a follow-up ticket, not this change.
- **Scope-drift grants carry into repair dispatches (#3772).** `cw dev-queue approve --scope-drift` now records a durable grant on the row (exact repo-relative paths, bound to the branch head, repository, review policy and plan of record). A REVIEW-to-IMPL repair dispatch re-verifies the grant and presents only the paths it does not cover, instead of the full extra list. Grants are reused only while the row identity, repository, PR (when both are known), review policy, plan fingerprint and head ancestry still match; any other case re-presents the full list (fail closed). The carry is IMPL-only. A regress into PLAN drops the grants. `--scope-drift` now refuses glob, directory, absolute, `..`, control-character (including Unicode line separators) and leading or trailing whitespace paths. `cw dev-queue show` gains a `scope_decision` object (owner, carried and new paths, next action) for a `plan_scope_drift` park. Caveats: the dev-queue schema is v64 (`TicketTask.scope_grants`); an older cw that resaves `dev_queue.json` drops the grants, which restores the per-dispatch behaviour.
- **MCP courier turns for the outbox drain (RFC 0019 O2b, #3740, ADR-0023).** An outbox entry whose tickets binding has a codex MCP realization is now posted by one agent turn per drain step, not left unreachable. A declared server takes one post turn checked by read-back. A plugin app (no `mcp_servers` entry, #3695) takes before-snapshot, post and after-snapshot turns, and is delivered only when the before/after delta is exactly the expected marker comments. Nothing is retried; a timeout is `unverified`. Courier cost shows up as an optional `turns` key on outbox events, only after a courier turn (R20). Unreachable-binding releases file one gate record per (client, binding) episode for every cause, via `gate_filed` on the existing marker (R25); a missing `needs_you.py` never fails a drain. `OutboxConfig.enabled` defaults to true, so every client with an MCP tickets binding and a codex realization starts making agent turns on the next tick after upgrade; opt out per client with `outbox.enabled: false`.
- **Operator checklist (ADR-0023).** Before trusting the courier on a Linear host, confirm on a real plugin-app host: (a) codex accepts `-c apps.<id>.default_tools_enabled=true` (unverified premise R23); (b) Linear keeps the HTML-comment marker line and returns it from the list tool (R24; run `tests/fixtures/tracker_io/linear_marker_probe.json` against a live host, out of this change). If Linear strips the comment, dedup is blind and an entry can re-post, and read-back settles `unverified/readback_mismatch`, never `delivered`.
- **Cross-repo and ticket-id dependency holds (#3634, follow-up to #2321).** `cw dev-queue hold` now takes `--until-pr-merged <N | owner/repo#N>` or `--until-ticket-merged <TICKET>` (exactly one). A ticket resolves once, at hold time, to its recorded PR, which must be open; a COMPLETED dependency ticket never releases a hold, only the PR's own recorded merged state does. The sentinel gains an additive `blocker.depends_on_pr_ref` (`"owner/repo#N"`), which arms an auto-release only for the holder's own repo: a worker ref to any other repo parks `awaiting_operator` and pages `session.needs_attention` with `paused_status: dependency_ref_not_own_repo`. `TicketTask.blocked_on_pr` is now a typed reference: a same-repo hold is still stored as a bare int, a cross-repo one as `{repo, number}`, so `cw schema show ticket-task` prints `blocked_on_pr` as `integer | {repo, number} | null`. On the read surfaces `blocked_on_pr` stays an int: `cw dev-queue show --json` and `cw dev-queue tasks --json` add an additive `blocked_on_repo` (null for same-repo). `ticket.held` adds `pr_repo`, `previous_pr_repo` and `via_ticket`; `WatchedPr` adds `cross_repo`. Merge evidence is keyed by repo and number, so a merged `other/repo#5` never releases a same-repo hold on `#5`. **Rollback note:** the dev-queue schema version does not change, so recognise cross-repo data by content. Before rolling back, requeue or cancel every hold whose `blocked_on_pr` is an object (an older cw cannot load a store holding one), and dismiss or remove every `watched_prs` entry with `"cross_repo": true` (an older cw would read it as an own-repo fact). No verb dismisses a watch: edit `dev_queue.json` with the dispatcher stopped. See `docs/dispatch-runbook.md` (Dependency holds).
- **Snapshot-delta and layer-scan primitives (#3368, #3383).** `scan_declared_servers` separates absent from unreadable config layers and reads the project chain for a turn's scratch cwd. `TurnStatus` gains `already_present`, and the status-to-reason map is exhaustive over it.
- **Courier refresh for MCP-bound ticket snapshots (RFC 0019 T2b, #3760, ADR-0023).** A codex REVIEW pass, a claude confirm round invoked from the codex stage, codex IMPL entry and codex FINALIZE entry on a client whose tickets binding has a codex MCP realization now refresh the snapshot through one read-only agent turn: one turn per pass, up to 300 s. It fails to `ticket.snapshot_degraded` (`courier_unreachable`, `turn_failed`, `refused`, `no_binding`), runs on the last snapshot, never parks, and never files a gate record. Operator notes:
  - The plugin-app turn is prompt-only read-only, and a write by it is undetected.
  - `bindings.tickets.operator_ids` still gates which comments bind.
  - The MCP refresh records with author-conflict detection on, GitHub stays off, and `ticket.snapshot_author_conflict` can now fire on refresh. The flag is sticky.
  - The CLI claude confirm and the local executor paths are unchanged.
  - There is no config switch. The REVIEW reversal is dropping `refresh=True` (T2's one-liner); IMPL and FINALIZE stage-entry refresh stays, so the courier there is disabled by dropping the `courier=` argument.
  - The operator checklist is in the dispatch runbook and has not been run (R23).

### Changed

- **The codex IMPL quality gates accept a hook that rewrites the turn's own files (#3686).** A red gate that only rewrote paths the turn already changed (a formatter hook) is re-run once and accepted when the re-run is green and leaves the tree alone; the commit carries the formatted content and the result's friction gains `codex_fix_gate_autofixed`. A rewrite outside the touched set, a deletion or rename, or a re-run that is red or dirties the tree parks `impl_failed` with the original gate output. `_commit` now re-measures the staged set after the gates, and a rewrite that empties the diff parks `impl_failed` (`repair_turn_made_no_change`). This supersedes 1.103.0's "the IMPL and FINALIZE quality gates keep today's behavior" for IMPL only; FINALIZE is unchanged and a per-gate switch is #3689. Known limit: the cycle ref preserved on a later park pins the hook's rewritten tree, not the pre-rewrite tree.
- **`TrackerClass`, `TrackerKind` and `tracker_kind` are removed (RFC 0019 X1, #3713).** This is an internal API; consumers read `resolve_tracker`, which is unchanged. There is no config, CLI, event, schema, persisted-row or schema-version change, and no migration. The H2 guard in `tests/test_backend_branch_guard.py` now also covers tracker-identity comparisons (`TRACKER_LINEAR`, `TRACKER_GITHUB_ISSUES`, `"linear"`, `"github-issues"`), with its own allowlist and cap. `requeue._review_reentry_deliverable` is unchanged.
- **A parked row frees its lane slot once its worker is settled (#3774, R4).** A `BLOCKED_ON_USER` row counts toward its lane's cap only while it has a live worker or an unsettled claim (a named session that is not terminal or is missing from state, `fix_dispatch_launched_worker`, or `launch_marker`). Otherwise it stays parked and visible and frees its slot; release goes through ordinary dispatch admission. The client ceiling and host budget are unchanged. Operator note: (a) a freed slot returns on release through normal admission only, with no opt-out and no new persisted state; (b) a per-lane `max_parallel` still bounds concurrent live workers, not parked rows; (c) `cw dev-queue status` keeps `blocked=` as the raw count and adds `parked=N` plus a `parked (slot free)` line, printed only when N > 0; (d) `cw orchestrate` and the `dispatch.tick` `lanes[...].blocked` value now mean slot-occupying parks, with no key change; (e) the class-13 advisory names only slot-holding parks, and the class-5 and tool_denied recipes say "may hold a lane slot"; (f) this reverses #2321's choice that a `dependency_unmerged` park with no `blocked_on_pr` keeps its slot: it now frees the slot once its worker is settled and stays visible until an operator requeues it. `docs/adr/0006`, ARCHITECTURE §7.4 and §8.4, the dispatch runbook, `docs/events.md` and `docs/headless-contract.md` are amended to match.
- **Every cw daemon worker runs under `--permission-mode auto`, whatever its pinned model (#3626).** The `bypassPermissions` fallback for non-auto-capable pins is removed, along with the model allowlist behind it. Unpinned and pinned clients alike now get `auto`. Operator note: (a) a pinned model that does not support `auto` upstream (for example Haiku 4.5) now fails upstream instead of running under bypass; the way to keep bypass for a single call is an explicit `permission_mode`. (b) There is no per-client permission override; to change a client's mode, change the code. (c) Only cw's native daemon permission mode changes; the Opus 5.5 effort default is unchanged.
- **Unreadable config layers now refuse a launched write-capable turn (#3368, R22).** A codex config layer that exists but cannot be read or parsed refuses the turn before launch (`MCP_SERVER_UNNAMED`). This also reaches `codex_stage_post` (stage posts) and `codex_review_persist` (codex verdict persist), both through `post_parts_via_turn`. A missing config still proceeds.
- **Outbox drain help and unconfigured wording.** `cw outbox drain` names the tickets binding instead of `gh`.
- **Later stages run on the ticket snapshot, and one evaluator decides which comments bind (RFC 0019 T2, #3712).** Codex IMPL, codex FINALIZE, review passes and the fix loop read the ticket from the recorded snapshot instead of fetching it themselves, refreshed at stage entry and at every review pass. `review.operator_context_undelivered` is retired: no review records it and it leaves the default operator-forward set (the enum member stays for old logs). Its replacement is `ticket.snapshot_degraded` (`kind` `refresh_failed` or `read_untrusted`, one event per degraded stage call, not forwarded), and `ticket.snapshot_author_conflict` (forwarded) is new. A stage whose refresh failed runs on the last snapshot and never parks; codex IMPL with no usable snapshot at all still blocks `plan_missing_context`, and FINALIZE and REVIEW continue without ticket text. Operator notes:
  - `bindings.tickets.operator_ids` is now read. GitHub ignores it. On a non-GitHub tracker a comment binds (operator comments, steering, the approved plan) only when its `author_id` equals one of the ids (casefolded), so the default, an empty list, binds nothing: opt in by listing your tracker ids. Snapshot comments are ordered oldest first, and "newest" means the last qualifying comment in that order. The claude-native bindings block now lists the ids.
  - GitHub behavior change: the per-pass refresh means a review sees a refreshed title and body mid-review, not just new comments.
  - Cap regression: the former uncapped live comment read is replaced by the capped snapshot read (1000 comments, 4 MiB). A thread over the cap records `ticket.snapshot_degraded` (`cap`) on every pass and the pass runs on the last snapshot.
  - Snapshot files accumulate, one per pass, and each holds the full comment bodies of the ticket thread: a new sensitive-data surface on disk until retention (#3715) lands.
  - Reversal: the per-pass refresh has no config switch. Remove `refresh=True` from the `context_for_client(...)` calls in `cw.codex_background` and `cw.cli.review.confirm`; the non-refreshing context then reads the stored snapshot. The stage-entry refresh stays. (The `snapshots.resolve(task, "review")` call in `_prepare_review_pass` is not the switch: it also supplies the snapshot the operator-comment, voided-finding and disposition readers consume.)
  - Residual trust risk, accepted as designed: on non-GitHub trackers the approved plan and steering bind on the model-reported `author_id`. cw computes `agent_authored` from the comment body, and the new `author_conflict` flag marks a comment id reported with a contradicting `author_id`, but a consistently wrong id on a new comment is not detected.
  - `SnapshotComment` gains `author_conflict` (default false) with no schema version bump. Downgrade note: an older cw reads a snapshot file written by this version as `invalid`, which degrades per the rule above.
  - Local plan fallback narrowing: local IMPL reads the plan from the snapshot, so a GitHub row with no snapshot digest now yields `plan_missing` where it used to fetch the plan live.
  - Codex FINALIZE no longer needs the tickets binding: `STAGE_NEEDS` flips it, so the `harness-capabilities` row reads `not needed` and the tick no longer scans FINALIZE rows for `binding_unreachable` or `binding_unbound`.
  - Debt: the sign-off readers, including `requeue._review_reentry_deliverable`, still read the tracker live and are untouched.
  - Import layering: `cw.dev_queue` no longer imports `cw.codex_review`. It reads the codex MUST_FIX park reason from `cw.auto_dev_result` (`CODEX_MUST_FIX_FINDINGS`, the one definition, which `cw.codex_review` re-exports), because the review context now imports `cw.ticket_snapshot`, which imports `cw.dev_queue`.

- **Ticket snapshot store and spawn-time context render (RFC 0019 T1, #3711).** A digest-keyed, content-addressed store of the ticket as the tracker reported it at intake, under `state_dir()/ticket_snapshots/<client>/<digest>.json` (`cw.ticket_snapshot`). `cw ticket snapshot TICKET -c CLIENT` fetches a `github-issues` ticket itself, or reads one cw-defined stdin document with `--from-json -` on any other tracker, records the digest on the queue row, and renders `.cw/context.json`. Dispatch re-renders `.cw/context.json` from the store on every spawn whose row has a digest; a render that cannot be done records `ticket.snapshot_render_failed` and the spawn proceeds without the file. Codex PLAN writes the GitHub snapshot after its prefetch. Dev-queue schema v63 adds `snapshot_digest` and `snapshot_fetched_at`. Each comment is stored with its raw tracker values plus `agent_authored` (computed by cw) and `minimized`. No trust is evaluated here. Caveats for operators:
  - the stage docs still hand-overwrite `.cw/context.json` until T2, and no binding reader of the store exists yet;
  - GitHub `author_id` is the login; T2 compares logins case-insensitively;
  - an unset tracker takes the model-reported stdin path (strict `resolve_tracker(...) == "github-issues"`), and the snapshot records no provenance field in T1; T2 decides binding;
  - the store has no retention, so each refresh adds one file (follow-up filed);
  - codex PLAN source skew: the stored snapshot comes from a separate third `gh` call and can differ from the text the PLAN agent saw if the issue changed between calls;
  - an older cw reading a v63 `dev_queue.json` drops the two fields on resave, as with every prior additive bump.
- **Harness capability declarations, declared not enforced (RFC 0019 H1, #3708).** A frozen `HarnessCapabilities` model (`cw.models.capabilities`) declares what each harness supports: stages, skills, subagents, binding probe, sandbox modes, clean-mode review, review engine, repair entry, tool narrowing and usage source. `cw schema show harness-capabilities` publishes it. A `harness-capabilities/<client>/<lane>/<backend>` doctor check lists the declarations per lane and never warns. `cw.binding_probe.probe_binding` reports a tri-state tickets-binding reach, with no callers yet. The executor stage pre-flight reads the declarations (RFC 0019 H2, #3709, under Changed).
- **Outbox store for prose posts made with no agent present (#3705, RFC 0019 O1).** A per-client store under `state_dir()/outbox/<client>/`: one `<id>.body` and one `<id>.json` record per entry, keyed by the idempotency key `(role, ticket, marker)` so a repeated enqueue returns the existing entry instead of storing a second post. Entries move `pending`, `claimed`, then `delivered`, `unverified` or `failed`, and a claim whose owning process is provably gone is restored to its prior state by the next `claim` (never by age). The store is guarded by a new leaf lock named `outbox` (ADR-0019). `cw outbox list` shows entries newest first, with `-c/--client`, `--state`, `--limit` and `--json`, and never reads a body or recovers a claim. Operator note: this is the store only. There is no drain, no producer wired to it, no events and no retention yet, so nothing writes to it in a running cw; follow-up tickets add those.
- **One bindings-block renderer, injected at spawn for every harness (RFC 0019 R2, #3703).** `cw` renders a single delimited `Bindings` block per client and harness from the `bindings` config and the project tracker. The effective tickets system is `bindings.tickets.system` when set, otherwise the project tracker; GitHub therefore uses the `gh` path and no MCP PLAN target, including for migrated legacy gates. The block is written into `cw-context.json` as `bindings_block` (context schema v21), inlined into the codex PLAN/IMPL/FINALIZE and opencode PLAN/IMPL prompts, and prepended to the local harness's task-context file. The opencode-only `opencode_tracker_prompt.py` is replaced by it. A new `mcp.<harness>.tools` map names each ticket operation's MCP tool; the codex PLAN turn and the tracker-IO turn use the named tools and keep the Linear defaults for any they do not name. The codex addendum names the tickets operations instead of hard-coding `get_issue`/`list_comments`. **Operator note:** replace a migrated legacy gate with `bindings: {tickets: {system: github-issues, cli: gh}}` when configuring GitHub explicitly. See `config/CONFIG_REFERENCE.md` (Role bindings).
- **`cw outbox drain` and the dispatch-tick drain launch (RFC 0019 O2, #3706).** `cw outbox drain` posts a client's `pending` and `unverified` outbox entries to its `bindings.tickets` tracker when that binding has `cli: gh`, through the existing `cw.gh` wrappers, and dedups each part on a `<!-- cw-outbox:<marker>:<i>/<n> -->` line found in one comment listing, so a re-run posts only missing parts. It takes `-c/--client`, `--limit`, `--force` and `--json`, prints one summary line per client, and exits `0`, `1`, `2` or `75` (another drain holds the client's lease). Each dispatch tick launches at most one detached drain per client, only for pending entries that are not held and that no unreachable marker covers; the tick persists no progress state, and a crash-looping drain logs a WARNING per non-zero exit without being suppressed. The outbox store gains a claimed-to-pending `release`, an `operator_authored` flag and record schema version 2; there is no migration because no version 1 record has shipped. Four events: `outbox.entry_delivered` (audit only), `outbox.entry_unverified`, `outbox.entry_skipped` and `outbox.entry_pending` (forwarded by default). The `review.verdict_comment_*` events stay until RFC 0019 O3 (#3468 decision; see `docs/events.md`). New per-client `outbox: {enabled: true, max_entries_per_run: 20}`. **Operator note:** nothing enqueues to the outbox until O3, so a running cw does nothing new. A failure on one ticket holds only that entry; a binding-level failure marks the role unreachable. After fixing the cause, run `cw outbox drain --force -c <client>` to retry held entries and clear the markers. `outbox.enabled: false` stops the tick's launch, and a plain `cw outbox drain -c <client>` on such a client is refused unless `--force`. See `docs/dispatch-runbook.md` (Outbox drain).

### Changed

- **`cw review settle`, `cw dev-queue approve --post-marker`, `cw dev-queue resolve --post` and the gate-recipe comments are enqueued to the outbox instead of printed or posted inline (RFC 0019 O3b, #3754).** None of the four makes a tracker call, and the drain (`cw outbox drain`, or a dispatch tick) delivers the comment. `outbox.enabled: false` stops the drain, not the enqueue. A failure to queue warns on stderr and never changes an exit code, the recorded row or the tick. Operator notes:
  - `cw review settle` no longer prints the disposition marker block to stdout. It records the row, then queues the `REVIEW-FINDING-DISPOSITIONS` block as the ticket's own comment on any tracker (producer `review-settle`), and prints `settle: queued the disposition marker for <ticket> (<client>) (outbox entry <id>).` `--out <file>` still writes a copy. A ledger over the part cap is never split: it is not queued, a stderr line says so, and the `--out` file is the one to post by hand.
  - `approve --post-marker` (producer `approve-post-marker`) and `resolve --post` (producer `resolve-post`) queue through the outbox and no longer refuse or skip on a non-GitHub tracker; the "tracker is not GitHub" echo is gone and the `--post-marker` tip is shown on every tracker. New echo lines: `--post-marker: queued the plan-approved marker comment ...`, `--post: queued the relay block ...`, and on a repeat `... is already queued (entry <id>, state <state>) — no duplicate queued.`, which replaces `Skipped --post: identical to the latest recorded entry`.
  - An existing pre-O3 plan-approved marker comment carries no `cw-outbox` line, so the first `approve --post-marker` after this upgrade for an already-marked draft posts one duplicate. The marker is audit-only and nothing reads its fingerprint.
  - A gate-recipe comment (`auto_approve_clean_review`, `auto_adopt_clean_plan`) on a Linear client is now queued and delivered through the drain instead of failing for want of `gh`.
  - `src/cw/cli/dev_queue/_tracker_post.py` and its tests are deleted; the two producers that used it enqueue through `cw.outbox_producer`.
- **Codex verdict, PLAN/park and PR-link comments are enqueued to the outbox instead of posted inline (RFC 0019 O3, #3707).** The enqueue path makes no tracker call, and no row transition waits on an entry. Delivery waits for the next dispatch tick (`launch_outbox_drains`), so a comment that used to appear immediately now lags by up to one tick. Linear and other non-GitHub entries stay pending with a forwarded `outbox.entry_pending` until the MCP courier (O2b, #3740) merges; nothing is lost.
- **Retired events.** `review.verdict_comment_posted` and `review.verdict_comment_unverified` are no longer emitted; the enum members stay for old logs. `review.verdict_comment_unverified` leaves the default operator-forward set. An explicit `event_types` entry naming it stays accepted. Delivery is reported by `outbox.entry_delivered`, `outbox.entry_unverified`, `outbox.entry_skipped` and `outbox.entry_pending`.
- **`review.verdict_comment_skipped` means "nothing enqueued" only.** Reasons: `outbox_enqueue_failed`, `plan_refused`, `body_too_long`, `free_text_ticket`, `already_posted`. The payload keeps its keys and adds `entry_id` (null unless an existing entry is the reason). `already_posted` means an entry with this marker already exists, not that the comment is on the tracker. An identical retry is a benign duplicate and still forwards.
- **`outbox.enabled: false` stops only the drain launch.** Enqueue is unaffected, so entries (including raw verdict text, `redacted=false`) accumulate with no drain and no retention bound until #3715.
- **GitHub clients with no `bindings.tickets` block keep mirroring.** With no block and an unresolved or explicitly resolved GitHub tracker, the drain targets `gh` in the client's git dir; no `bindings` edit is needed. A non-GitHub tracker with no block stays `binding_unreachable`. A GitHub client whose `bindings.tickets` is mcp-only (no `cli`) used to get inline `gh` posts and now has no `gh` target: its entries go `binding_unreachable` and sit pending, announced by `outbox.entry_pending`; give it a `cli: gh` realization to mirror.
- **A tick-side binding reachability preflight replaces the tracker-MCP gate, and doctor folds two checks into the capability rows (RFC 0019 H2b, #3744).** With `bindings.tickets.preflight.enabled`, dispatch still parks a PENDING row before claim when its harness verifiably cannot reach the tickets binding for a stage that needs it, and now decides which stages need it from the capability declarations (`STAGE_NEEDS`: claude-native and opencode PLAN/IMPL, codex PLAN/FINALIZE, as before). Every read goes through `cw.binding_probe.probe_binding`. Unknown reads still fail open, and a codex PLAN/FINALIZE row on a non-GitHub tracker with no usable `servers.codex` still parks. Operator notes:
  - Renamed dispositions. A park now carries `binding_unreachable` (plugin or server absent or disabled), `binding_unbound` (the codex unbound case) or `binding_tool_missing` (new: a declared `bindings.tickets.mcp.codex.tools` name is excluded by that server's codex `enabled_tools` allowlist). The old `tracker_mcp_gate` disposition reads as `binding_unreachable` through `canonical_reason`, so rows already parked under it stay operator-gated. `blocked_reason` stays `tracker_mcp_unavailable_pre_dispatch`.
  - Renamed skip reason. The `dispatch.tick` `skip_reason` is now `binding_blocked`; the old `tracker_mcp_gate_blocked` reads as `binding_blocked`, so a pending-skip streak spans the rename.
  - New event key. The park's `session.needs_attention` event appends `need: "tickets"` after its existing keys. A tool-missing park's `details` ends `; missing_tools=<a,b>`.
  - Tool-name check scope. Only codex has a tool-list source (its `enabled_tools` config allowlist, read in process; not a live exposure list). claude-native and opencode report `tools: unknown` and fail open; nothing is spawned or contacted on the tick.
  - Retired doctor checks. `tracker-mcp/<client>/<lane>/<backend>` is folded into `harness-capabilities/<client>/<lane>/<backend>`, which now reports the tickets binding's reach and the tool check, FAILs when a routed stage is undeclared or when an opted-in client's row would park, and is otherwise OK: the old check's WARN states become OK with the state in the detail, an unbound binding reads `unbound`, and a skipped read reads `unknown`, never `missing` (#3306). `all-codex-lane/<client>/<lane>` is retired: its clean-mode confirm WARN now rides the lane's `review-convergence/<client>/<lane>` row. The retired names stay mentioned in the docs for one release. The declared-only caveat still applies (#3307).
  - Codex CLI park streak. The `codex --version` pre-spawn park (`codex_not_found`, `codex_version_unknown`, `codex_version_probe_timeout`) is unchanged and still counts toward the three-park lane breaker backstop; the streak now lives with the shared pre-spawn park, and a capable probe still clears it.
  - The legacy `tracker_mcp_gate` and `tracker_mcp_gate_blocked` aliases are removed by a follow-up ticket after this compatibility release.
- **One generic stage pre-flight replaces the per-backend executor guards (RFC 0019 H2, #3709).** The local, opencode and codex executors now park a spawn from their capability declaration (`cw.stage_preflight.first_unmet`), checked in order: stage declared, clean-mode review, review engine, repair entry. Parks still happen after claim and before any binary or endpoint probe, so attempts and the persisted result shape are unchanged. Operator notes:
  - Renamed reasons. Every stage park now reports `stage_unsupported`, with `blocker.details` naming the harness and the stage. Old to new: `finalize_unsupported_backend` (opencode FINALIZE), `codex_review_only` (codex HARDEN), and `opencode_harden_not_implemented`, `opencode_plan_not_implemented`, `opencode_impl_not_implemented`, `opencode_review_not_implemented` and `opencode_finalize_not_implemented` all become `stage_unsupported`. `retry_eligible` and `stage_reached` are unchanged per park (HARDEN still leaves `retry_eligible` unset). Rows already parked under an old name are still known: readers map it through `canonical_reason`. `codex_review_only` and the `opencode_*_not_implemented` names were previously flagged as unrecognized and no longer are.
  - Unchanged names: `clean_review_unsupported_backend`, `review_engine_unsupported_backend` (and its dedicated disposition) and `repair_entry_unsupported_backend`.
  - `local` behaviour change (#3219): `local` declares IMPL only. A lane routing PLAN, REVIEW, FINALIZE or HARDEN to `local` now parks `stage_unsupported` instead of running the aider IMPL path without a contract. A clean-mode local REVIEW lane parks `stage_unsupported` instead of `clean_review_unsupported_backend`.
  - `cw doctor` wording for `local` changed: `review-convergence` names `stage_unsupported` and drops "earlier stages still run", and `harness-capabilities` says the declaration is enforced by the stage pre-flight instead of "declared, not enforced". Neither check changes severity.
  - A `stage_unsupported` park carries disposition `blocked`, as `finalize_unsupported_backend` did; no disposition is added.
  - The old names and the alias table are removed in the release after the one that first contains this entry, tracked by the follow-up removal ticket **#3750** (Remove RFC 0019 H2 legacy stage-preflight reason aliases after compatibility release). That ticket removes the aliases and canonicalization compatibility path, the old documentation rows and mentions, the alias assertions in `tests/test_stage_preflight.py`, and the old-reason parity rows in `tests/fixtures/stage_preflight/old_guard_parks.json`.
- **Stage docs speak in roles (RFC 0019 R3, #3704).** The intake Tracker Resolution section is now a pointer to the rendered `Bindings` block (read from the `bindings_block` key of `.claude/cw-context.json` in a claude-native session), with the `github-issues` / `cli: gh` hard rules kept in role words. Tracker operations in the auto-dev stage docs are written as `tickets` role operations (get-issue, list-comments, create-comment) instead of `get_issue` / `list_comments` / `gh issue` mappings. Headings, `**Post to Linear:**` lead-ins, `plan_source` values, sentinel reasons and the tracker post seam are unchanged. The codex plan and finalize goldens are regenerated; the impl golden is unchanged. A new doc lint, `tests/test_stage_docs_role_terms.py`, fails on a tracker tool name or an operation table outside a fence, except on allow-listed seam and D-D3 lines.

### Fixed

- **Adopted-pin settle no longer retries terminal rows (#3721).** `settle_adopted_pins` now skips adopted rows in a terminal status (completed, failed, cancelled). A merged PR's deleted head branch made the origin read fail every tick, so the `adopted_pin_settle_deferred` warning repeated forever and the stale rows consumed the 8-row-per-tick settle cap. The `adopted_repin_due` flag is left set, so a requeued terminal row is still settled. No schema, event or config change.
- **Detached codex, opencode and aider workers no longer inherit the dispatcher's stdin (#3696).** `_launch_logged_subprocess` now passes `stdin=subprocess.DEVNULL`, which removes the inherited-stdin precondition for a child that blocks reading stdin. The operator-reported opencode hang was not reproduced in cw, so this fix does not confirm that hang's cause.

### Fixed

- **A REVIEW-regressed IMPL row now gets the REVIEW verdict's findings (#3694).** A row regressed from REVIEW or FINALIZE back to IMPL is no longer blocked as `existing_branch_work` when its worktree holds a blocking verdict. The verdict's MUST_FIX findings (severity, file, summary, evidence) reach the claude-native agent through `queue_metadata.regress_review_findings`, and the codex agent through a prompt section, as untrusted evidence keyed to `reviewed_sha`. Delivery does not depend on a PR, and holds on each IMPL retry until the next REVIEW pass rewrites the verdict. The `existing_branch_work` block names `regress_review_findings: withheld (<reason>)` when findings are withheld. A requeue into IMPL echoes whether they are delivered. opencode and local IMPL runs receive nothing (RFC 0018 D-4). Operator direction and claude-native REVIEW-park verdicts are not delivered; a fix outside the plan's files still needs `cw dev-queue approve --scope-drift`.
- **Operator note: cw-context schema 21 to 22.** A worktree rendered before this upgrade reads as not clean-mode until its next spawn, because `queue_peek_convergence` compares the context schema version by equality.

## [1.103.1] - 2026-11-18

### Fixed

- **Independent review confirmation survives foreground tool limits.** Claude and OpenCode workers start or resume full confirmation through `cw review converge confirm-job`, and finalize uses the same command for conflict-resolution confirmation. The reviewer runs without a deadline, and bounded foreground polls retrieve its durable result for the exact HEAD and diff base. An interrupted review cannot supply a verdict. Upgrade the installed cw CLI together with the worker commands.

### Deprecated

- **`tracker_mcp_gate` is deprecated in favor of the new per-role `bindings` block (RFC 0019 R1, #3702).** A client's `bindings` names, for each of `tickets`, `knowledge`, `code_host` and `chat`, the system playing the role and how each harness reaches it (an MCP server or plugin per harness, or `cli: gh`); `cw schema show bindings` prints the schema. An existing `tracker_mcp_gate` still loads: it is migrated into `bindings.tickets` with one warning per client, and setting both is an error. No consumer changes behavior. Operator note: `cw doctor` now shows a `bindings/<client>` warning for every migrated client until `bindings.tickets.system` is set, and fails it when that system differs from the project's `tracking.primary.system`. See `config/CONFIG_REFERENCE.md` (Role bindings).

## [1.103.0] - 2026-11-16

### Fixed

- **A codex fix cycle whose only failure is a pre-commit hook reformatting its own touched files is accepted instead of parking `codex_fix_gate_failed` (#3684).** A gate that fails red and itself rewrites files is now re-run once, after the rewrite. If the rewrite stays inside the cycle's measured touched set, deletes or renames nothing, and the re-run is green and leaves the tree alone, the cycle commits the formatted content and records the existing `codex_fix_gate_autofixed` friction token. Anything else (an out-of-touched rewrite, a deletion or rename, a red or dirtying re-run) parks with the original gate failure text. A gate that fails without touching files is unchanged. New WARNING outcomes `rewrite_applied`, `rewrite_rejected_scope` and `rewrite_rejected_red` appear on the `codex_fix_gate_autofix` log line. **Known limits:** only the codex fix loop opts in. The IMPL and FINALIZE quality gates keep today's behavior and park a hook-rewriting gate as before; parity is tracked in #3686. The acceptance applies to every gate in the fix loop and has no per-gate switch yet; that is tracked in #3689. On a rejected re-run the hook's rewrites are not reverted before the cycle's edits are pinned and reset (the existing park path).
- **Installed `~/.claude` links no longer vanish mid-install; gate-key fences retry a transient miss (#3662).** `scripts/install-skills.sh` builds each command, script and skill link under a hidden temp name and renames it over the old one (skill repoints need `mv -T` or `mv -h`, probed at runtime, else the old `rm -rf` plus `ln -s`); links already pointing at the right target are left untouched. The four `gate_key.py` fences resolve the helper through the new `cw resolve-installed`, which polls up to 10 s and accepts only a non-empty regular file, logging each candidate's state on failure. Operator note: reinstall cw so `cw resolve-installed` exists; `No such command 'resolve-installed'` means the installed cw is older. The cause of the 2026-11-14 transient gaps is not established, and this does not claim to fix it.

## [1.102.0] - 2026-11-16

### Changed

- **Codex reviewers run a lean, cw-owned profile (#1711); fix cycles retain host safety policy.** Reviewer argv adds `--ignore-user-config`, `--strict-config`, `-c project_doc_max_bytes=0`, `-c mcp_servers={}` and ten `--disable` features right after the sandbox and approval pair. Fix argv keeps the explicit cw-owned sandbox and approval pair and the host `config.toml` safety controls. Each reviewer pass writes `codex-review-profile.json` to the session diagnostics dir. Operator note: the personal `~/.codex/config.toml` no longer influences cw review runs (auth in `$CODEX_HOME` still works), and a host whose credentials or provider are selected by `config.toml` keys fails its reviews loudly (not probed). `project_doc_max_bytes=0` drops a client repo's `AGENTS.md` policy, because no cw module inlines it; the agent spec, `.claude/review-extras.md` and the repo policy cw inlines survive. Also not probed: whether `mcp_servers={}` removes system- or project-layer servers. Flags were probed on codex 0.167.0 only; an older codex fails the reviewer as `codex_error`. See `config/CONFIG_REFERENCE.md`.

- **Watched PRs retire, and hydration is capped (#3654).** A `WatchedPr` is dismissed (`status: dismissed`, kept, not deleted) once its PR is MERGED or CLOSED and no non-terminal row of its client references it through `blocked_on_pr`. The release tick retires it in the same save that releases the referencing row, and the hydrate pass sweeps it. Hydration skips dismissed and terminal watches and fetches at most 20 active watches per pass, oldest-hydrated first. The release evidence index ignores dismissed watches, and a dismissed watch never collides with a new registration. Operator note, accepted limits: a CLOSED-unmerged dependency hold whose PR is later reopened is no longer re-observed and stays parked until requeued or re-held; watches that always fail to fetch take a slot each pass; dismissed entries are not pruned; the board badge for such holds is deferred. See `docs/dispatch-runbook.md`.

### Fixed

- **npm gates are derived from the project's declared `scripts`, not a fixed triple (#3665).** `detect-gates` on a `package.json` project now emits `lint` only when `scripts.lint` is declared, `test` only when `scripts.test` is declared (the `npm init` placeholder is skipped), and `typecheck` as `npm run typecheck` when `scripts.typecheck` is declared, otherwise `npx tsc --noEmit` only when a root `tsconfig.json` exists. Workspaces monorepos whose root has no tsconfig now get their declared typecheck script on the codex fix loop instead of a failing `tsc` run. Operator note: a repo with no `scripts.test` now has no test gate where it previously had a failing `npm test` gate. An unparseable `package.json` logs a warning and yields no script-derived gates. `detected_from` still lists `package.json`.

- **`prep_pr_state.py` no longer silently ignores `quality_gates.ci_evidence` when its `python3` has no PyYAML (#3673).** Without PyYAML the map cannot be read, and every gate used to fall back to a local run with nothing in the output saying so. When the base branch's `.claude/project-config.yaml` declares a `ci_evidence` key (a text scan of the committed file; a value of exactly `{}`, `null` or `~` does not count), `ci-reuse-plan` now returns a `hold_error` park (cause `pyyaml-unavailable`), so headless finalize parks `awaiting_ci_evidence` with `ci_evidence_hold_error:` instead of running the gates locally. `ci-deferral` exits 1, which the create path already treats as "run every gate locally and record friction `ci_evidence_unavailable: ci-deferral <cause>`". `gate-ci-evidence` keeps its JSON and adds a stderr warning. Operator note: install PyYAML into the `python3` that runs `prep_pr_state.py` (or remove the `ci_evidence` entry); `cw dev-queue requeue` re-parks until then. Known residual: the scan does not track `quality_gates:` nesting, so an unrelated key named `ci_evidence` elsewhere in the config also parks. The codex lane runs the script under cw's own interpreter and is unaffected. No sentinel schema change.

## [1.101.0] - 2026-11-15

### Added

- **`cw dev-queue hold <ticket> --until-pr-merged <N> -c <client>` parks a row behind an unmerged same-repo PR (#2321).** It replaces the cancel, comment and requeue workaround. The row becomes `BLOCKED_ON_USER` with the new disposition `dependency_hold`, `blocked_reason: dependency_unmerged` and `blocked_on_pr: <N>`, with its session cleared; `cw dev-queue show` and `tasks` display `blocked_on_pr`. It accepts PENDING and BLOCKED_ON_USER rows and refuses a row that already has a PR, a row bound to a live session (close it first with `cw spawn close`), and a PR that is merged, closed, unverifiable or in another repo (one `gh pr view` call outside every lock; `<N>` is a positive same-repo number, with no `owner/repo#N` or ticket-id form). A repeat on an operator hold is `unchanged`; `hold` on a worker-parked `dependency_hold` converts it to an operator hold. The serve tick releases an operator hold to PENDING when the PR merges under any `reap_policy`; a PR closed unmerged never releases it and emits one `session.reap_proposed` with `proposed_action: dependency_hold_pr_closed_unmerged`. `WatchedPr.source` gains the value `dependency_hold` with no schema bump, so an older cw reading it fails `source` validation. Rolling back after a hold has registered a watch needs that watch removed first; `cw dev-queue` has no command for it. Holding an already-`BLOCKED_ON_USER` row overwrites its disposition and `blocked_reason`: a same-status move emits no `task.transition`, so every mutating `hold` (held, moved or converted) records a new `ticket.held` event carrying what it replaced (`previous_disposition`, `previous_blocked_reason`, `previous_pr`, `cleared_session_id`); `hold` also prints it and logs it at INFO. `cw dev-queue status` lists only `occupies_lane_slot` occupants in its lane breakdown, `cw dev-queue show` / `show --json` (`TicketView.blocked_on_pr`, additive, no schema bump) and the `tasks` `BLOCKED_ON` column show the PR, and the echoed row after `hold` carries a `blocked_on_pr:` line.
- **`blocker.depends_on_pr` on the `dependency_unmerged` sentinel (#2321).** An optional positive same-repo PR number (`bool`, `0`, negatives, floats and digit strings are rejected; no `schema_version` bump), emitted by the Stage 0 intake exit when the ticket names exactly one verified-open blocking PR. Routing reads it from the raw blocker dict, never from `details` prose, and stamps the park `dependency_hold` with `blocked_on_pr`. A park without the id stays `awaiting_operator` and keeps its lane slot. A worker park with an id follows the lane's `reap_policy` on release (the default `signal_only` only stamps `stale_gate_detected_at`), still emits the existing `session.needs_attention`, and a `dependency_unmerged` park never charges `unproductive_attempts`. `/auto-dev` intake documents the exit in the new `intake.sentinel-dependency-unmerged` section.

### Changed

- **The Stop hook's transcript-candidate discovery has one definition (#3623).** The hook cwd and the recorded worktree, de-duplicated and resolved through `claude_project_dir`, were located by two copies, one in the #2135 park and one in the #2348 auto-continuation. Both now call `cw.cli.stop_hook.transcripts._transcript_candidates`. Internal: no behavior change.

- **A `dependency_hold` row that carries `blocked_on_pr` no longer occupies its lane slot (#2321).** `occupies_lane_slot` gains a second carve-out beside `terminal_sibling` (#2100): a `BLOCKED_ON_USER` row with disposition `dependency_hold` and a `blocked_on_pr` frees its slot, so a row waiting on a merge cannot starve its lane. Every other `BLOCKED_ON_USER` row is unchanged, including a `dependency_unmerged` park with no id, `merge_gate_blocked` and `stale_dispatch`. The per-client ceiling stays session based, so a freed row's still-live old session keeps counting toward it. `dispatch.tick` `blocked` and `lane_occupants` stop listing freed rows. Release stays serve-tick only (`release_stale_gated_tasks`); the dependency-hold and `prior_pipeline_pr_open` parks now register a `WatchedPr` so the tick can see their PR. `dependency_hold` is operator-gated and in neither `HOLD_DISPOSITIONS` nor `DRAIN_DISPOSITIONS`, so `drain` and `cw doctor --reap` leave it alone. ARCHITECTURE.md §3, §4, §7.4 and §8.4 and ADR-0006 are amended. Operator note, accepted limits tracked in #3654: no code retires a `WatchedPr` (the same limit #1927's stale-dispatch watches already have), hydration re-fetches every active watch with no cap or terminal skip, a leftover client-tagged watch makes another client's hold or watch on the same repo and PR collide, and a held row whose PR closed unmerged or whose id cannot be resolved has no board badge. Operator note, side effect: a worker `dependency_unmerged` park with an id still emits `session.needs_attention` and, since `dependency_hold` is not an attention-digest disposition, is no longer digest-buffered.

- **`cw orchestrator-start` attaches the new session by default; `--detach` opts out (#3667).** On a terminal (stdin and stdout both a TTY) the command now runs `claude attach <short id>` after spawning and blocks until you detach (Ctrl+Z; do not use Ctrl+D). Operator note: a script that runs `cw orchestrator-start` in a real terminal now attaches and blocks; pass `--detach` to restore the old return-immediately behavior. A non-TTY caller never attaches and never blocks; it prints `Attach with: claude attach <id>`. There is no env-var gate or opt-in. An attach failure (`claude` missing, or a non-zero attach) prints the exact attach command to stderr and the command still exits 0 for the spawn; the session is kept.

### Fixed

- **The codex lane writes the engine-defer settlement row (#3636).** A codex fix loop's final clean pass that ran the review engine alone and whose gating findings were all deferrable SHOULD_FIX never wrote the dev-queue settlement row, so the review attestation could not reconcile the engine's FAIL summary and the lane never reached an engine-backed PASS. Both lanes now call one decision core (`cw.dev_queue.review_engine_defers`), and the codex clean pass files its defers and records the row before the ledger commit. Any other pass is unchanged; the row write stays best-effort and fail-closed.
- **The codex fix-loop prohibition parser takes backticked names only from the prohibition clause (#3204).** A backticked name is forbidden only when it sits after a matching prohibition phrase and before the first `;`, reuse/keep/approved/allowed word, or colon that follows an already-named item. Approved paths in the same sentence no longer park a cycle. Already-recorded row entries benefit on their next fix-loop run; no migration. `TicketTask`-style names inside the prohibition clause are still forbidden. An allow word placed after a name (e.g. "`X` is allowed") does not exempt it. The observed #2633 resolutions comment now yields one forbidden token instead of two.
- **The pre-push diff-cover hook no longer loses the push to an idle ssh connection (#3222):** `/ship-it` Step 2 exports a `ServerAliveInterval`/`ServerAliveCountMax` keepalive for ssh remotes when no ssh setting already exists, and the contributor docs (CLAUDE.md, INSTALL.md) describe the `~/.ssh/config` fix. The hook's checks are unchanged.

## [1.100.0] - 2026-11-14

### Added

- **Dispatch cancels a PENDING PLAN/IMPL row whose GitHub issue is already CLOSED instead of spawning a worker for it (#1605).** Before the claim, dispatch reads the issue state with `gh issue view <T> --json state` outside every lock (GitHub-tracked clients only; Linear, other and unset trackers are never read). A CLOSED issue moves the row to `CANCELLED` with no attempt charged and records a per-task `dispatch.tick` with `skip_reason: "ticket_closed"` and `cancel_reason: "ticket_closed"` (new additive enum value). A failed or ambiguous read never cancels. Reads are capped at 10 per client per tick with a 25 s budget; a row past the cap is held `PENDING` for that tick and read on a later one, never claimed unchecked. Reverse with `cw dev-queue requeue <T> -c <client> --from-cancelled`; the requeue sticks while the issue stays closed, and neither the concierge cancelled-row restore nor `auto_fix_ci` un-cancels a guard-cancelled row. The cache lives in `dispatch_state.json` under `ticket_state_probe`.

- **Plan stage verifies quotes a plan attributes to the ticket (#1502, #1523).** A new advisory pre-pass, `.claude/scripts/check_ticket_quotes.py`, runs before each Plan Reviewer spawn and checks every quoted span the plan attributes to the ticket, a ticket comment, an acceptance criterion or a binding resolution against the live ticket text (title, body, operator comments and binding resolutions; agent-authored comments are excluded). The orchestrator merges each unmatched quote into the Plan Reviewer findings as MUST_FIX with the new reserved category `Citation`, the reviewer gains Check 5 to render the verdict, and a Citation-only MUST_FIX gets its own independent one-shot revision cycle that does not consume the standard revision budget. A missing, stale or failing script fails open with a friction line; there is no new `blocker.reason` and no marker bump. Not wired into the codex PLAN executor (deferred, manifest element `plan.ticket-quote-pre-pass`).

### Fixed

- **Codex fix-loop gates no longer share one tmp root, so a concurrent run cannot prune a live pytest basetemp (#3646, follow-up to #3392).** With `TMPDIR`/`TMP`/`TEMP` unset (#3392), every gate run used the platform default, so gates for different worktrees shared `/tmp/pytest-of-<user>/` and pytest's startup pruning could delete a sibling's live basetemp mid-run. Each gate subprocess, each declared autofix and each autofix re-check now gets its own private `cw-gate-*` dir (mode 0700) with `TMPDIR`, `TMP` and `TEMP` all set to it, outside the worktree and `$HOME` as before, removed when the gate returns. The parent is the first usable of `/tmp`, `/var/tmp`, `/usr/tmp`, never the process env, which in the detached codex driver is the worker's `<worktree>/.cw/tmp`. A scratch dir that cannot be made parks `codex_fix_gate_failed` as `unavailable`; a dir that cannot be removed logs `codex_fix_gate_scratch_leftover`. Operator note: a hard-killed cw can leave a stale `cw-gate-*` dir (safe to delete); the `detect-gates` and `gate-timeout` launches keep the variables unset, and the worker `<worktree>/.cw/tmp` convention is unchanged.

- **A review engine round whose same-round SHOULD_FIX defers all settled now attests instead of skipping (#3625).** A FAIL engine summary whose gating findings are all deferrable SHOULD_FIX, each recorded by `cw review converge record-round` on the dev-queue row at the reviewed head and settled `defer` in the ledger, is reconciled to PASS at attestation time, with those findings counted as debt. Any other FAIL summary still skips `engine_mismatch` and writes nothing. The dev-queue schema goes to 62 (additive `review_engine_settlements`, no migration filler). The codex lane does not write the record yet; that follows in #3636.

## [1.99.0] - 2026-11-14

### Added

- **Per-client worker effort** (`ClientConfig.worker_effort`, #2350): forwards
  `--effort <level>` to `claude --bg` for DAEMON-origin workers, from both the
  initial spawn and resume re-spawn. Closed set `low`, `medium`, `high`,
  `xhigh`, `max`, plus `inherit` to emit no flag. Unset defaults to `medium`
  only on full `claude-opus-5-5*` model ids. USER-origin sessions are
  unaffected. No per-stage override. The effort is not persisted on the
  session; a recorded `Session.worker_effort` is a follow-up.

- **A `large_diff` review adds a Transitive Impact lane and tree access, on both review paths (#2086).** When the branch diff is `large_diff` and code changed, the reviewer roster gains a Transitive Impact Reviewer (the SysAdmin spec, framed to trace changed producers and contracts through real callers, consumers, persisted data, reruns and rollout). On the Claude-native path Architecture, Test Quality and Transitive Impact also get their own isolation worktree, checked out at the pushed branch, falling back to a degraded diff-only lane. The codex lane now measures `large_diff` over the whole branch on every pass (it used the hint-only tier before), so a Small-tier `large_diff` branch gets the Large list there too; the measurement fails open to the unscaled roster. Small-tier diffs that are not `large_diff` keep the same 3 to 4 lanes. No new config key or event.
- **`cw dev-queue usage-limit clear -c <client>` lifts a usage-limit back-off window early, and `status`/`doctor` show active windows (#3547).** After a manual account reset, the clear probes the account (`claude -p "Reply with exactly: WORKER-OK"`), refuses while it is still limited or when the probe cannot tell (`--force` skips the probe), then removes the client's window and releases every future `next_eligible_at` wait on its PENDING rows; gate-block waits and `spawn_error_count` are kept. `--dry-run` prints the plan and changes nothing. A running dispatch loop drops the window on its next tick through a new per-client clear mark (`usage_limit_cleared` in `dispatch_state.json`); no restart. The clear records `dispatch.usage_limit_cleared` with `trigger: "operator"` and additive keys, and the loop suppresses its own lapse event on that tick. `cw dev-queue status` gains a `Usage-limit windows:` block and a per-client `usage_limit` key in `--json` (additive); `cw doctor` adds an advisory `usage-limit/<client>` line per active window. Operator note: a detection that really happens after the clear re-arms the window; re-run the clear.
- **Headless workers that end a turn with text and no sentinel get one fixed nudge, up to twice per stage (#2348).** The Stop hook sends a `block` decision with a fixed reason asking the worker to finish and emit its sentinel or a blocked sentinel. The counter lives on the dev-queue row and resets on stage change. Each continuation records `session.stop_continued`. Claude-hosted workers only; usage-limit, API-error, scheduled-wakeup, background-task and tool-error turns are excluded.

### Fixed

- **Adopting a PR with an in-progress CheckRun no longer refuses it as malformed (#3627, #3207).** gh reports `"conclusion": ""` for a QUEUED or IN_PROGRESS CheckRun; the adopt classifier now treats that as no conclusion yet (pending). A COMPLETED CheckRun with an empty conclusion and any unknown non-empty conclusion are still refused.
- **`cw worktree gc` gates on the code host, not the ticket tracker (#3534).** gc now examines Linear-tracked and untracked clients whose repo is on GitHub, and skips only when `origin` is missing or not a github.com repository, with a message naming the origin rather than the tracker. Unchanged: locked, dirty and live-session worktrees are still always skipped, and dry-run stays the default. Operator notes: (1) a client with no tracker config, previously skipped, is now examined when its origin is on github.com; (2) GitHub Enterprise and other non-github.com hosts are still skipped (support filed as #3640); (3) a bare `cw worktree gc --apply` now reaches previously skipped Linear-tracked and untracked clients with a github.com origin, so run a dry run first. gc's own safety rules are tracker-independent and unchanged.
- **A release install (`uv tool install` from GitHub or the registry) no longer reports `skills-commands-drift` OK when it ships no skills (#3579).** The check used to skip every non-local install silently. It now compares the four command docs shipped in the wheel with `~/.claude/commands/`, checks that `~/.claude/skills` exists, and checks the version of any checkout a command link points into. Findings warn and print the command to install the rest. Operator note: until #1536 lands, skills for a release install need a clone at the matching tag plus `./scripts/install-skills.sh`; `uv tool install` alone does not provide them, and `uv tool upgrade` does not refresh the links.
- **`cw dev-queue approve --scope-drift` drops review feedback pinned to a superseded head (#3637).** A drifting IMPL round can move the branch head past the stored `review_feedback`'s `reviewed_sha`; the re-run then refused that feedback at its Stage 2 guard (`review_feedback_stale`) and parked `impl_failed`. The grant now drops the feedback (and `red_pr_recovery_sha`) in the same save when the head no longer matches, and keeps it when it still names the current head (codex parks before its commit). The CLI prints the dropped sha and the `requeue --stage impl --review-feedback-file` recovery command; the `ticket.approved` event gains `dropped_review_feedback_sha` only when something was dropped. Operator note: to re-run with a fresh report, requeue with `--review-feedback-file`.

## [1.98.0] - 2026-11-13

### Fixed

- **Plan-stage Self-Verified premises are bound to the check that produced them (#2343).** The Product Manager Reviewer stamps each `Verified: YES` premise with `Observed-at`, `Kind` and `Tool-call`, a new stdlib script (`.claude/scripts/check_premise_evidence.py`) validates their shape and the dispatch time window, and a stale or unbound premise is downgraded to `unverified` instead of surviving as "verified". A failed re-verification is `Verified: NO`, never carried forward. The script proves freshness shape only, not that the quoted call ran. Prose and script only: no schema, `blocker.reason` or status change.
- **Docs debt swing: stale runbook, ADR, RFC and docstring statements corrected (#3136, #3289, #3290, #3324, #3325, #3385, #3401, #3403, #3413, #3457).** Docs and docstrings only: the R10 cursor-loss replay condition; RFC 0018's no-Claude scope (engine round only) and D-7 manifest dispositions; ARCHITECTURE §7.15 (uncapped non-stop post-lock jobs) and §8.16 (either bound missing); the opencode guard count; the sentinel open/close spelling; the `build_stage_prompt` docstring; `review.verdict_comment_posted` on a verified post; the `_install_python_findings` docstring.

- **Test-gap and state-backup debt swing (#3104, #3105, #3114, #3119, #3214, #3283, #3284, #3285, #3286, #3414, #3415, #3416, #3417, #3467).** Three operator-visible changes: the one-time legacy `sessions.json` backup is now copied to a temp sibling and moved into place, so a failed copy no longer leaves a truncated final `.sessions.json.0.x-backup` that the once-only guard would trust; v1 PR-channel messages must carry `source_id`, `event_id`, `head_sha` and `event_time` explicitly (null when unknown), and `PREventMessage.from_wire` returns None for a v1 message missing one. The measure script `scripts/measure_skill_catalog.py` skips dangling or non-file demand entries and names an unreadable one by `<dir>/<file>` (tooling only). The rest is test pins and one runbook sentence: the HMAC covers exact body bytes, `event_id` does not.

- **Tracker-IO doctor, audit and turn hardening (#3306, #3307, #3308, #3309, #3353, #3366, #3368, #3383).** `cw doctor` names a skipped MCP declaration read as "MCP declaration not read: tracker is unset" instead of "no tracker_mcp_gate.servers entry", and every non-enabled reading (absent, disabled, unverified) carries a "declaration-only check; auth, env and headless load unverified" caveat; the ENABLED text is unchanged. The verdict and plan audit event's `content_sha256` now hashes the marked, redacted bodies as posted (one body hashes to itself; several join with a newline), where it previously hashed the pre-redaction text; historical events keep the old definition. A failure while surfacing a verified tracker-IO post is logged as `tracker_io_surface_failed` and no longer escapes the review persist path. The codex tracker-IO, plan, finalize and impl turns now also disable MCP servers that only the system layer (`/etc/codex/config.toml`) declares, so a system-layer server can no longer stay enabled on those turns; a system name cw cannot address refuses the turn with `mcp_server_unnamed`. Internal: one `ClientConfig.tracker_mcp_server` lookup replaces seven hand-rolled copies, `OperatorConstraintsSource` is compared by enum, and the tracker-IO status map is typed.
- **Plan-stage resumed rounds fold operator answers into the plan before review (#2258, #2176, #2181).** A new Step 1c.0a folds the operator's answers to parked ambiguities and to advisory plan-review findings into the draft before the stations re-review it, and the Working-plan rule makes the validated text the only plan the rest of the round reads. Station prompts carry the decisions, and a finding a decision fully answers is labelled `Decided:` with a verified verbatim quote. The label never changes severity or gating. Prose only: no schema, `blocker.reason` or status change, and codex parity is deferred (#3464).

### Added

- **Headless finalize defers `ci_evidence`-mapped gates to CI instead of running them locally (#3618).** When the base branch's committed `quality_gates.ci_evidence` maps a detected gate, the headless create path (`/prep-pr` Step 7, and codex FINALIZE) skips that gate, opens the PR unarmed under a per-worktree `ci-hold` and parks the row with the new open-enum `blocker.reason: "awaiting_ci_evidence"` (no `schema_version` bump; PR url in `pr_info`; flavors `deferred`, `pending`, `red`, `hold_error` in `blocker.details`). `cw dev-queue requeue <T> -c <C>` then runs the reuse pass, whose Step 4c.6 asks one new `prep_pr_state.py ci-reuse-plan` call: gates whose mapped checks are all green at the PR head are skipped, a pending, missing or red mapped check parks again (never run locally, never armed), and everything else runs locally. `gate-ci-evidence` gains `outcome`, `check_state` and `failed_url`; `ci-deferral` is new; `prep_pr_finalize.py` gains `ci-hold set|status|release`, honoured by `check-automerge-allowed`, `arm-automerge` and the `verify` downgrade, evaluated by ancestry so later commits on the branch leave it in force, and released only by the green reuse pass. A repo with no map, no entry, an unreadable config, a stale script or any helper failure behaves as before; interactive runs never park. Interactive `/prep-pr` and interactive finalize are unchanged apart from releasing a hold on the passing path.
- **Step 2.5 gate 3 runs a project-declared `tests.prepare` step before the claimed test command (#2179).** A project sets `tests.prepare` in `.claude/project-config.yaml` (for example Godot's `godot --headless --path game --import`) and the gate runs it in the clean gate worktree first. Absent by default, so repos without the key are unchanged. A malformed key, an unreadable config or a failing prepare blocks gate 3 as `impl_failed`. Backed by the new `cw tests-prepare ROOT` command.
- **`cw doctor` reports old unrecorded daemon workers the leaked-worker sweep spares (#3257).** The new advisory `spared-unrecorded-workers` lists roster workers that no cw session names, whose `startedAt` is at least 180 s old, and that are not evidenced orphaned (cwd outside every configured client's cw worktree base, a removed client or changed `worktree_base`, or an unreadable `clients.yaml`), each with its short id, cwd and the remedy `claude stop <short_id>`. It is read-only, is not a wedge finding, and no `--reap` selector acts on it; a hand-launched non-cw `claude --bg` worker also appears and can be ignored. Workers with no `startedAt` are not listed. Operator note: stop a listed worker by hand after checking its cwd for unsaved work.
- **`TicketTask.stage_entered_at` records when a row entered its current stage (#2155).** ISO-8601 UTC, whole seconds, `Z` suffix. Set at enqueue and on every stage advance or regress; unchanged by a same-stage requeue (including `requeue --from-completed` at finalize). Lets a consumer tell a between-stage `pending` wait from a lane-cap wait without a first-seen ledger. Present in `cw dev-queue tasks --json` and `cw schema show ticket-task`; the dev-queue schema moves to 60, the field is nullable, and pre-v60 rows load `None`. Dispatch behavior is unchanged.
- **`cw dev-queue status --json` gains live per-client counts and `tick_ts` (#1586).** Each client entry carries `pending`, `running`, `blocked`, `completed`, `cancelled` and `failed`, the same numbers as the text table (one shared counter), read from the queue at call time rather than from the last tick, plus `tick_ts` (the `Z`-suffixed time of the tick that `skip_reason`, `freshness_detail` and `blocked_branch` come from, `null` without a tick). `blocked` counts `blocked_on_user` only, and `awaiting_operator_signoff` rows appear in none of the six keys. A client with queued tickets but no tick, paused lane or held row now appears in the output.
- **The Stage 2 impl prompt asks for an override-set mypy sweep, per-guard kill-checks and a sensitive-carrier grep (#2084).** The scoped `uv run mypy <touched_files>` gate cannot see a subclass override in another file, so a base-class signature change passed locally and failed `[override]` in CI. The impl agent now also runs mypy on the package holding the overrides, never baselining that error. Each new conditional, guard, default or list argument gets a revert-and-confirm-red kill-check, recorded as a `kill_checks` friction key with a `Kill-checks run:` line in the next commit body (the friction report is authoritative when no later commit exists). A sensitive-carrier grep over changed files requires a justification or sanitizer routing for each hit. Docs-only: no schema change, no new `blocker.reason`.
- **`cw guard-git-stash` refuses bare `git stash` and `git stash pop` from a headless worker (#1418).** The git stash stack is one reflog shared by every worktree and session, so a pop can apply and drop another session's work and an unrecovered stash silently loses a worker's own. The new PreToolUse hook is the fifth command on the Claude worker's `Bash` matcher (after `cw guard-hook-install`) and exits 2 on bare `git stash`, `push` or `store` with no message, `save`, `pop`, `clear`, `apply`/`drop` with no stash argument and `branch` with fewer than two positionals; `push -m <tag>`, `apply <sha>`, `drop <ref>`, `store -m <tag> <sha>`, `list`, `show` and `create` stay allowed. The refusal names the safe form (a temporary WIP commit, or `push -u -m <tag>` then `apply <sha>`, never `pop`). The shell scanner moved from `cw guard-hook-install` into a shared `cw.cli._shell_scan` with that guard's behavior unchanged. The same rule is now prompt text: Worker Execution Discipline rule 4, the impl and review fix-loop prompts, `CLAUDE.md`, the shared stage preamble that every opencode prompt and codex render reuses, and the codex fix prompt's scope rules. Operator notes: there is no config key and no event; an existing worktree picks the hook up on its next spawn, not mid-run; codex and opencode workers have no hook and are covered by prompt text only; git aliases and scripts that call git internally are not caught.

- **A mid-turn usage-limit act whose stop stays pending now pages once (#3397).** When an `auto` act's stop is still unconfirmed (the surface is still listed or the roster is unreadable) 900 s after the act's decision, reconcile records one `session.needs_attention` with `paused_status: "usage_limit_act_stalled"` (canonical payload plus `act_started_at`; the breadcrumb names the age and surface). It fires once per act, latched by the new nullable `UsageLimitAct.escalated_at` (no dev-queue schema version bump; a row persisted without the field loads as `null`). Signal only per ADR-0014: the row stays `RUNNING` under its act and nothing is parked, stopped or requeued, and no push notification is sent. `cw orchestrate watch` shows it as a page distinct from the act's own `usage_limited_mid_turn`; the breadcrumb is in `cw event tail` only.

- **Operator signal for a run of roster-skipped reconcile ticks (#3335).** When the tick's lockless roster snapshot is stale or missing on 3 consecutive ticks (`ROSTER_SKIP_ATTENTION_THRESHOLD`), reconcile emits one fleet-wide `session.needs_attention` with `paused_status` `roster_skip_streak` (`client` `""`, no push), stays silent while the streak lasts and re-arms after a tick that used the roster. A failed roster read keeps the daemon-outage path and does not count. The count is per process. `cw event tail` and the operator channel show the event; `cw orchestrate watch` filters it (no client), like `gh_availability_outage`.

### Changed

- **Tooling debt swing (#3141, #3187, #3213, #3322, #3327, #3329, #3330, #3406).** The resolution-cap consolidation warning (and `GUIDE.md`) now also names the attempt count, cost totals and session binding that `cw dev-queue remove` then `add` resets, not only the ledger. `prep_pr_finalize.py arm-automerge` runs the merge-time CHANGELOG freeze guard only after the read-back shows the PR is neither armed nor MERGED, so an already-armed PR makes no baseRefName view, fetch or freeze-script call; the refusal JSON is unchanged, and a PR armed before a release cut is covered only by the CI merge-time step. `check_changelog_frozen.py --warn-on-error` now warns and passes when git cannot be launched, and the other modes exit 1 with a clean message instead of a traceback. The `cw worktree changelog-sync` help and the README row now document the already-ancestor and in-progress-merge refusals. The `#2676` absent-owner-record text now cites its follow-up, #3210 (the released `[1.92.0]` entry also lacks the number and is frozen, so it is left as is). Internal: one `NO_CLIENTS_MSG`, a single `_abort_merge` helper in `changelog_sync`, and `Stage` members in the contract renderer.
- **The `cw doctor` `session-outcomes` warning names the error and the remedy, and session-event literals have one home (#3123, #3124).** When the event inbox or history cannot be read, the warn detail now carries the exception type and its message (an `OSError` names the failing file) and says to run `cw event session-outcomes --days 7` to reproduce it; `ok`/`warn` are unchanged. Internal: the payload values `usage_limited_mid_turn`, `usage_limit_cutoff`, `phantom_reap_merged` and `operator_close` now live in the leaf module `cw.session_event_vocabulary`, which the reconcile and `cw spawn close` producers and the audit-only `cw.session_outcomes` reader both import, so they can no longer drift apart; no emitted value changes.
- **`cw event record stage.*` guards the cw-context session_id derivation by ticket and warns when no session_id is resolvable (#3312, #3314).** When the nearest `cw-context.json` carries a `ticket_id` and the payload a non-empty one that differs from it (compared after `str()`, stripping whitespace and a leading `#`), the payload's `session_id` is no longer replaced: the event is recorded as given with a stderr warning naming both ids. A stage event left with no usable `session_id` (no context id and none in the payload) now prints a stderr warning. Exit codes and recorded payload shapes are unchanged.
- **Launch markers carry a clock-independent start (#3319).** `LaunchMarker` gains optional `start_since_boot_ns` (`/proc/<pid>/stat` starttime) and `boot_id`, stamped together when both are readable. For such a marker a wall-clock step past the 2 s tolerance no longer reads a live dispatcher as a recycled pid: the verdict compares the since-boot start, a different boot is owner-gone, and anything unreadable fails closed. No dev-queue schema bump; operator note: markers written by an older cw (and on hosts without `/proc`) keep the wall-clock verdict.
- **The impl Step 2.5 gate 4 failure text quotes the fix-all mypy rule and names the touched-file scope (#2261).** Stage 2 already requires a no-baseline repo to fix every mypy error in touched files, pre-existing ones included, but gate 4's `impl_failed` detail was only raw mypy output, so the orchestrator wrote its own prose and on #2228 framed the failure as a fork-point error-count delta that tolerated pre-existing errors. Gate 4 now requires the failure text to carry the verbatim errors, the Stage 2 rule quoted as written, and the touched files covered, and forbids delta framing on the no-baseline and strict-override branch. The baseline branch states its own no-growth rule. The standard itself is unchanged. Docs-only: no schema change, no new `blocker.reason`; pinned by `tests/test_mypy_baseline_gate_docs.py`.
- **`cw session send` no longer respawns a session whose `BLOCKED_ON_USER` park a message cannot clear (#2287).** The resume trigger now reads the owning row's `disposition`: it resumes only the parks that wait on an operator answer (`ambiguities_pending_resolution`, `premises_pending_verification`, `plan_pending_approval`, `review_pending_approval`, `stopped_without_sentinel`, and `blocked` with blocker reason `plan_ambiguous`). Every other park (a merge gate, dirty worktree, attempt cap, `awaiting_operator`, other `blocked` reasons, or no recorded disposition) reports `delivered=False` with a reason naming the disposition and keeps the message queued; the command still exits 0. An `IDLE` session no longer bypasses a `BLOCKED_ON_USER` row, and a row also matches through `codex_orphan_session_id`. Manual `cw resume` is unchanged and documented as ungated on disposition (ADR-0017). Known gap: parks that clear `session_id` are not seen by the gate.
- **`create_worktree` takes its reuse refresh as one options object (#2238).** The four keyword arguments `refresh_on_reuse`, `refresh_report`, `ticket_id` and `native_daemon` are replaced by one keyword-only `refresh: ReuseRefreshOptions | None = None`. `ReuseRefreshOptions` is a frozen dataclass exported from `cw.worktree` with the fields `report`, `ticket_id` and `native_daemon`. Passing it turns the refresh on; `None` (the default) is path resolution only, as before. The old form let a caller pass a report, ticket or daemon without turning the refresh on, and those values were then ignored; the new form cannot express that. The old keywords are removed with no alias, and the dispatch claim and fix-agent callers are migrated. Refresh behavior is unchanged.
- **`/harden-ticket` sweep upgrades (#1506, #1505, #1507, #2085, #1693).** The sweep prompt carries four mandatory mechanical checks (module size, existing test helpers, named paths, cited mechanism claims) and four questions (numeric claims, causal claims, mutation-proof vacuity, self-created verification evidence), and its plan-quality list names the six recurring review-round classes. Section 3 gains a resolution self-critique step (mechanical lint, doc-conformance, critic framing) that runs before `Proceed.`. An optional step 2b probes runtime-only facts and records them in a redacted `Probed facts` section (exit codes and error class or shape only). A new `references/sweep-checklist-cases.md` holds the historical cases each check would have caught. Skill guidance only; no code or command changes.

- **Three duplicated helpers are shared, with no behavior change (#3159, #3162, #3179).** The sidecar status path, fail-open read, swallow-and-log write and interval-due check that `session_auto_prune` and `worker_tmp_retention` each carried now live in `cw.sidecar_status`. The degrade-to-defaults `orchestrator.yaml` loader used by the doctor checks is `cw.doctor._shared.orchestrator_config_or_default`, replacing a private function in `config_checks` and a copy in `sessions_auto_prune`. The free-space and free-inode floor comparison is `cw.disk.space_exhausted` and `assess_mount`, used by both doctor worker-tmp checks and the dispatch disk-pressure probe. The old private helpers are removed with no alias.

### Fixed

- **Fix-dispatch reads the duplicate-row the handoff writer stamps (#3313).** `cw.reconcile.fix_dispatch` now resolves a `(ticket_id, client)` through the same newest-live, then newest-blocked, then newest selection as `record_pending_fix_dispatch`, and its detectors consider only that row per key, so a stale latch on an older duplicate row neither hides a live handoff nor holds a per-tick dispatch slot.
- **Worker-lifecycle docs and predicate cleanup (#3151, #3152, #3240, #3251, #3256, #3258).** `route_emitted_result` now uses the shared `holds_staged_emit_result(include_consumed=True)` instead of a private copy (behavior unchanged), and `cw spawn close` on a signoff-parked row is pinned to re-park it at the gate. `ARCHITECTURE.md`, ADR-0006, the `live_home_reason` docstring and the dispatch runbook now say the leaked-worker sweep stops only terminal-session and evidenced-orphan workers and describe what it spares; ADR-0014 gains a `Clarification (#3256)` recording the sweep's 180 s age gate as a narrow, evidence-triggered exception to invariant 1.

- **A missing literal `Recommendation: ADOPT|PARK` token no longer parks an item whose prose already resolves it (#1500).** The headless ambiguity gate now runs a pre-partition format check (Step 4a.0 of `/auto-dev-plan`) that re-prompts the emitting agent once to re-emit the block with the typed line on every item, and the Step 1b emit instruction and the Product Manager Reviewer's Mode 1 spec say to write the literal token even when the prose resolves the question. An item still lacking a well-formed token after that single re-prompt is adopted only when its own text unambiguously adopts the plan's assumption under closed criteria (no blocking signal, no product/scope, public-contract, destructive, or auth touch); everything else stays parked under the existing fail-closed default. `malformed_recommendation_count` is taken after both steps. Prose only; the interactive branch and the ADOPT bar are unchanged.

- **Usage-limit arm path (#2276, absorbs #2274).** The dispatch loop's arm now persists the window, verifies it by read-back, and only then records `dispatch.usage_limit_armed`, so a failed save leaves no armed event (a warning is logged and the window still backs off in memory). The reconcile fallback arms only known clients with no open window, so it can no longer overwrite a live parsed deadline with the flat one. `usage_limit_armed_at` is documented as fleet-level (the latest arm time across clients); no persisted shape or event payload changed.

- **Codex PLAN and engine-round cleanup (#3432, #3436, #3438, #3441, #3445, #3446, #3484, #3490, #3498, #3499, #3526, #3527, #3536, #3537, #3550).** The engine aggregation turn shares the role runner's audit-flag degrade-and-retry (a spawn error that names `--json` is no longer retried) and parses its output once. An unwritable aggregation scratch dir or schema file is now `engine_no_summary` instead of an exception. Aggregation failure reasons are checked against `AGGREGATION_FAILED_REASONS`, which gains the already-emitted `codex_input_too_large`, and retry eligibility reads a structured `SummaryFailure.failure_reason` instead of parsing the friction text. Lane start and round time share one manifest reader and one builder each for the unresolvable and refusal blocks. A re-park now backs up a changed `.cw/plan-draft.md` to `.cw/plan-draft.md.bak-<ns>` (newest 5 kept, best-effort), and blocked PLAN exits take the draft fingerprint from the file on disk. A mixed MUST_FIX and SHOULD_FIX advisory station no longer lists its MUST_FIX lines twice in the park comment. Named constants replace the `agent_block`, `plan_unreviewable`, `plan_unsound` and `empty_diff_blocked` literals, the plan station role names and the codex FINALIZE PR-state and artifact-path literals, and `codex_fix_loop.commit.scope_violations` is public; no emitted value changes. Two operator-visible changes:
  - **#3498:** a completing codex PLAN run now replaces an existing `.cw/plan.md` once both binding review stations pass and both sign-off markers verify, instead of refusing with `codex_plan_artifact_missing` (the refusal wedged every requeue after a regress into PLAN). The previous file is snapshotted to `.cw/plan.md.bak-<ns>` first (newest 5 kept, best-effort), and the result's `friction_highlights` records `plan_md_replaced: old=<fingerprint|unreadable> new=<fingerprint> backup=<ok|failed>`. `backup=failed` means the snapshot could not be written, so the old plan cannot be recovered from a backup. A station block or a pre-write marker failure leaves the old plan untouched.
  - **#3445:** a `cw-engine.json` that is a directory on the default branch now reads as `manifest_invalid` (detail `unreadable: -`) instead of `no_codex_manifest`, both when the codex review lane starts and in the `cw doctor` `review-engine/<client>/<lane>` warning. Such a lane still parks as `review_engine_unsupported_backend` (not retry-eligible), and `cw doctor` still warns rather than fails. A missing manifest, a single-file-command skill and an unresolvable skill read as before.
- **`verify --require-monitor` no longer fails `monitor-registered` on a repo with `pr.auto_merge: false` (#3548).** Finalize Step 4c's re-verification previously regressed such rows to IMPL, which cannot register a monitor, parking them `impl_failed`; the check is now reported optional, with a warning. **Operator note:** no command change; repos with `pr.auto_merge` true or unset are unaffected.

- **Usage-limit and `warned_blocks` test and docstring cleanup (#3395, #3430, #3451, #3452, #3453, #3454).** The interrupted mid-turn act tests pin the exact tick each injection point finishes on instead of retrying once, and the transition failure matches on state rather than a cumulative save count. `_arm_and_persist_usage_limit_window` gains direct tests. The duplicated malformed-sentinel helpers are shared from one test helper module, and the `warned_blocks` dedup tests move into their 1:1 test files. The `_reconcile_usage_limited` docstring now documents `warned_blocks`, and the `usage_limit_windows` docstrings no longer say `loop` re-imports all three helpers (the module has four). No runtime behavior changes.

- **Reconcile debt cleanup (#3334, #3337, #3339, #3340, #3341, #3358, #3359, #3460, #3461, #3462, #3463, #3470, #3471, #3472).** A freshly spawned session is no longer read as a phantom by a roster capture taken while its `spawn_bg` and registration poll ran: `spawn_create_impl` and `cw start` stamp a new defaulted `Session.surface_bound_at` when they append the row (no schema bump), and one public `session_may_postdate_roster` predicate replaces the two cooperating slack helpers. The sessionless lost-row page names a same-ticket session whose ref may postdate the roster capture (annotated, without the `cw doctor --reap` suggestion). The unowned-running sweep's per-tick cap counts acts, not attempts, so rows that wait no longer starve newer candidates; a failed park or revert for one row (`CwError`, `OSError`, `ValueError`) is logged and retried next tick instead of aborting the sweep; and its four running-sibling checks share one `running_siblings` helper. The roster timeout comment now states that on an idle fleet a failed read proceeds on an empty roster by design (behaviour unchanged). Comments and tests drop the undefined #2550 M1/M2/M3 labels, and the reconcile tasks-package tests pin each name's defining submodule and forbid bare-package self-imports.

- **Fallback tmp retention accounts for unreadable `/proc` entries and records the real guard state; the doctor check reports it (#3246, #3163, #3193).** A process whose `/proc/<pid>` `cwd` or `fd` cannot be read (anything but the process vanishing, such as EACCES on another uid) is counted once per pid as `unreadable_procs` on the sweep result and the `worker_tmp_retention.json` sidecar (default 0, so old sidecars still parse); the count is accounting only and changes no removal, age or protection decision. A missing or empty root no longer records `proc_guard: false` unconditionally: it records whether `/proc` is readable. The `worker-tmp-fallback` doctor detail now shows `/proc guard on`, `/proc guard on, N processes unreadable` or `age-only (no /proc guard)` for an ok run, never as a warning, and no longer warns on a stale failed record when `worker_tmp_fallback_retention_enabled` is false. Tests-only follow-ups for traceability: #3169 (symlink-to-directory sweep case; the cross-device-directory case already existed), #3200 (`_merge_pressure` both-mounts-gate cases), #3202 (the retention test no longer reads the host's real `/proc`).

## [1.97.0] - 2026-11-12

### Added

- **Opt-in CI evidence for the finalize reuse-path quality gates (`quality_gates.ci_evidence`).** A repo whose CI already runs its quality gates can map gate names to CI check names in `.claude/project-config.yaml`; `prep_pr_state.py gate-ci-evidence <gate> --pr <N> [--repo o/r] [--base main]` then reports `skip: true` only when the map (read from the committed file on `origin/<base>`, so a PR cannot opt itself in) has an entry for the gate, the PR is open against that base, local `HEAD` equals the PR head read live from GitHub, and every mapped check finished green on that commit, and `auto-dev-finalize.md` Step 4c.6 skips that gate instead of re-running it locally. Check runs and statuses are looked up by name through `gh api`, not the 100-entry-capped `statusCheckRollup`. Every other outcome (no map, no entry, PR closed or retargeted, head moved, check pending/red/skipped/missing, `gh` unreachable, no PyYAML) is `skip: false` and the gate runs locally exactly as before, so a repo that does not opt in sees no change. No new `blocker.reason` and no schema change. See `config/CONFIG_REFERENCE.md` "Quality Gate CI Evidence".

- All-codex lane support (RFC 0018 D1, #3064, folds in #2463): `cw doctor` reports each lane whose stages all run on codex as `all-codex-lane/<client>/<lane>`, warning when clean mode leaves `review.confirm_backend` unset (the confirm default needs the `claude` binary); an opt-in operator probe `scripts/probe_codex_live_session.py` exercises codex create and resume (`docs/codex-live-session-smoke.md`); the contract manifest flips the 27 codex `fails-closed` cells to `implemented`, so no codex cell is `fails-closed`. The superseded branch `origin/codex/2463-headless-session-smoke` is left untouched.
### Changed

- **`prep_pr_state.py detect-gates` now reads the quality gates from the default branch's committed `CLAUDE.md`.** With no explicit `--claude-md`, gates come from `./CLAUDE.md` as committed on `origin/HEAD` (a subdirectory still reads its own `CLAUDE.md`), so a branch cut before a gate change, or one that edits its own gate list, is held to the default branch's gates, and a branch's own gate edits count once they merge. When there is no git repo, no `origin/HEAD`, or no such file there, it falls back to the worktree copy exactly as before, quietly (no warning). The result gains a `claude_md_source` key (`default-branch` or `worktree`); `detected_from` is unchanged. `gate-pass record` and `gate-pass check` follow automatically because they resolve gates through `detect-gates`. This applies to every repo that uses `/prep-pr`. `_run_git` gains a `quiet` option for callers where failing is the normal fallback.

### Fixed

- **Codex fix-loop cleanup (#3224, #3255, #3264, #3266, #3267, #3268, #3272, #3274, #3276, #3277, #3296, #3297, #3302, #3303, #3304).** The duplicate-reader signal now logs a WARNING and still fails open when `git grep` times out or exits with an error, and when its loop-wide diff read exits non-zero (for example an unresolvable loop start commit, which previously raised out of the guard; other git failures such as a missing `git` binary are unchanged). Its removed-name scan reads only `.py` paths. The post-restore hint drops a stale "only this cycle's changes are staged" sentence. Refused-cycle recovery docs now state which git failures pin a ref and the non-restorable staged-set exception, and the stale patch-file paragraph is gone. The divergence report's absolute threshold text is built from its constants (output unchanged). `cycle_restore.py` was split into `restore_report.py` with its public imports unchanged. The `FIX_LOOP_DIVERGING` and `FIX_LOOP_DIVERGENCE_DETECTED` comments now describe net progress (no values changed). Only the Unreleased section is edited, so gate 7 is unaffected.

## [1.96.0] - 2026-11-12

### Added

- **Codex runs the IMPL stage (#3061, RFC 0018 C2).** A lane whose IMPL stage resolves to `codex` now runs `cw codex run --stage impl` instead of parking `codex_review_only`: one write-capable `codex exec` turn edits the worktree under the lane's `fix_sandbox_mode` (`workspace-write`, the only accepted value; no timeout) and never stages, commits or pushes. cw then runs the file fence, gate 1 (`empty_diff_blocked`), the growth guard (repair rows only), gate 2 (`plan_scope_drift`) and the repo's quality gates (`impl_failed` with the gate output, never `codex_fix_gate_failed`), makes the one commit carrying the `Auto-Dev-Stage: impl-complete` trailer, pushes it, verifies origin's tip (`impl_not_pushed`), stamps `branch`, `fork_point_sha`, `commits`, `scope.files`, `scope.lines_actual`, `scope.tier`, `plan_source` and `review` over the model's sentinel, and completes through the door. A repair row (`review_feedback` set) is bound to the live PR first (`impl_failed`, `details` beginning `review_feedback_stale`), gets the report as untrusted injected data and, when `origin/<default>` would conflict, a cw-started merge the turn resolves. IMPL blocks carry `stage2_impl` and `next_actions: ["user_resolve_codex_impl_failure"]` and reuse existing reasons; new `details` markers are `existing_branch_work`, `merge_conflict_with_default_branch`, `review_feedback_stale` and `repair_turn_made_no_change`. `cw dev-queue recover-red-pr` now accepts a codex IMPL backend (opencode and local still refuse, #2983). The wheel ships `auto-dev-impl.md` as package data. Deferred: tracker-aware plan recovery (#3530), the pre-stage detector guard and merge-conclusion backstops (#3529), the claimed-test and mypy-baseline gates (#3531). **Operator note:** a failed push leaves the local commit, so a retried fresh row blocks `existing_branch_work` until you push or reset it.
- **Codex runs the FINALIZE stage (#3062, RFC 0018 C3).** A lane whose FINALIZE stage resolves to `codex` now runs `cw codex run --stage finalize` instead of parking `codex_review_only`: one read-only `codex exec` turn (a fixed `--sandbox read-only -c approval_policy=never` argv, no cw timer) returns only the PR title, PR body and the adjudication and override section text. cw does everything else in Python outside the sandbox: the MUST_FIX override check, the Detector Guard, the Step 4.0/4.0b approval fence (re-run immediately before the arm), the Step 4a merge gate, the quality gates, the default-branch merge probe, the push with origin verification, PR create or reuse, the mergeability check, auto-merge arming with a read-back, the PR-link comment (`kind: pr_link` on the verdict-comment events), the cw-stamped sentinel and the `s4_pr_created`, `s5_ci_waiting` and `done` stage events. Three new open-enum blocker reasons are registered: `pr_already_terminal`, `merge_conflict_post_push` and `scope_tier_unresolvable`, with rows in `docs/headless-contract.md` and `docs/session-disposition.md` and bullets in the `cw-orchestration` skill. The wheel now packages `auto-dev-finalize.md` and `prep-pr.md` under `cw/data/commands/`, pinned by two wheel-smoke CI steps. The review-debt re-file (#3543) and the merge-conflict resolution round (#3542) are not part of this executor.

- **Codex stage turns now record token usage, and opencode and local sessions record an explicit "unavailable" marker (#3063, RFC 0018 C4; closes #2837, refs #2842).** Every codex turn (PLAN, the plan review stations, IMPL, FINALIZE, the review roles, the engine aggregator, fix cycles and the tracker-IO post) is read through `codex exec --json` and its `turn.completed` usage lands in the new `Session.usage` (state schema 20: per-stage and per-model token totals plus a `recorded`, `partial` or `unavailable` state, written at the completion door; `None` for older sessions). `TicketTask.total_tokens` (dev-queue schema 59, nullable) sums input plus output tokens across a ticket's attempts, and `cw session show` prints a `usage:` line (`--json` carries the record). An optional operator `model_prices` map on a stage config (USD per million tokens, keyed by the exact `model` string; none ships) fills `Session.cost_breakdown`, which `total_cost_usd` adds only for a session with no self-reported `cost_usd`; `cost_usd` itself is never written. A completed turn that reports no usage records the `unavailable` state, one `usage_unavailable:` warning and a `usage_unavailable:` friction token on the stage result. opencode and local (aider) sessions record `unavailable` with reason `backend_output_unpinned` at harvest completion (no real opencode capture exists; the reader is #3552), with the friction token on harvest-synthesized results only. The Claude confirm lane records the envelope's tokens and model on its reviewer run records (cost stays logged, ADR-0021). Operator notes: the fix and tracker-IO `codex exec` argv now carry `--json` (the fix turn still has no `--ephemeral`; an older codex-cli that rejects `--json` is not retried on those two paths), and `config/CONFIG_REFERENCE.md`'s downgrade gate now expects state schema 20. The per-model spend report is follow-up #3551.

### Changed

- **The plan stage's premise partition now closes premises answered by a pre-existing binding resolution at the source (#1411, follow-up to #1325).** `auto-dev-plan.md` Step 4a gains a Resolution gate beside the Impact gate: a premise carrying a `Resolution: <identifier> — "<quote>"` sub-bullet whose identifier exists in the live binding set (`R<n>` or `row:<round>`) and whose quote is verbatim from it is routed to `self_verified` instead of parked, and the Product Manager Reviewer's Mode 1 contract gains the matching optional sub-bullet; a failed check falls through to the ordinary routing with an `unmatched premise resolution` friction line. The #1325 parser coercion is unchanged and remains the safety net. **Operator note:** no schema change and no `schema_version` bump; a ticket with a recorded resolution that answers a premise no longer parks for it.
- **Review-debt filing opens one roll-up issue per queue ticket instead of one issue per deferred finding.** `cw review adjudicate` and `cw review debt file` list a queue ticket's deferred findings as checklist items (`- [ ] **<severity>** <file> - <summary>`, with why-deferred, rule and fenced evidence) in a single `review-debt` issue titled `review-debt: #<ticket> — <N> deferred findings (<M> MUST_FIX)`; ticket #3060 filed 52 issues in two minutes and now files one. Each item carries its own `<!-- cw-review-debt: <key> -->` marker, so re-filing is idempotent, a later pass appends only findings not already listed (a ticked box is kept and never re-added), and a body that would pass `ROLLUP_BODY_MAX_CHARS` (60000) continues in a numbered `part <n>` issue instead of truncating a finding. The title count is set at creation and is not rewritten by an append. Legacy per-finding issues are neither migrated nor edited, and a finding they already ticket (open or closed-and-recorded) is still recognised and not listed again. Downstream: the row keeps one record per finding, so records share a `ticket_id`; `cw review debt link-pr` links each issue once, the close sweep closes a roll-up (key-less comment, `key: null` events) once every linked PR closed unmerged, and the debt auto-enqueue picks one record per issue ID, preferring the merged PR's, so a roll-up queues as one row. Emitted payloads (Linear, `auto_create_issues: false`) stay one per finding. No event type, `--json` field or headless-contract field changed. See `docs/dispatch-runbook.md` "Review debt filing".
- **The `.claude/scripts` coverage floor is raised from 50% to 84% (#2628).** `ci.yml`'s `Coverage floors` step and CLAUDE.md gate 10 now enforce floor(measured) − 2 after script coverage rose to 86%, per the #2249 ratchet. The `src/cw` floor (88%) is unchanged.
- **The codex fix loop's gate autofix adopts ecosystem defaults, and rejects deletions (#3421, #3427).** Decided and documented, no code change for #3421: the `detect-gates` ecosystem-default autofixes (`uv run ruff check --fix .` for `ruff`, `npm run lint -- --fix` for `lint`) are run like any declared autofix, matching `/prep-pr` Step 7. New for #3427: an autofix that deletes or renames a path the cycle changed is reverted and logged `outcome=reverted_scope`, like one that changes a path outside the cycle. **Operator note:** a red `ruff`/`lint` gate with an ecosystem default is autofixed and committed in-cycle instead of parking; a repo that wants no autofix declares its gates in a `CLAUDE.md` bash block (no autofix syntax). A per-gate opt-out key is a possible follow-up.

### Fixed

- **The codex fix loop's autofix revert no longer loses files or half-reverts (#3419, #3420, #3423).** The revert's `-z` path reads decode with `surrogateescape` (via a new `errors=` keyword on `cw._git.git_output`, default unchanged), so a non-UTF-8 filename no longer raises `UnicodeDecodeError`. A file that was git-ignored on disk before the autofix is never deleted, even when the autofix rewrote `.gitignore`. When the path-targeted revert fails (a directory turned into a file) or leaves the tree different, a `git read-tree --reset -u` fallback restores it while keeping review artifacts and those ignored files; the new WARNING lines `codex_fix_gate_autofix_revert_incomplete` and `codex_fix_gate_autofix_revert_fallback outcome=<restored|failed>` carry ticket, session, cycle and gate. If neither restores the tree the cycle now parks `codex_error` with the live tree pinned, instead of `codex_fix_gate_failed` over a half-reverted tree. `GateFailure` is now keyword-only (#3377).
- **An autofix that returns a touched path to its baseline content no longer parks `codex_fix_scope_drift` (#3424, #3426).** The cycle's path set is re-measured after green gates (and never grows past the fenced set), so the commit's staged-set check compares against what is about to be committed; an autofix that empties the cycle is a tolerated no-op. The non-ASCII C-quoted `touched` spelling is pinned by a test (#3425).

## [1.95.0] - 2026-11-11

### Added

- **Codex runs the PLAN stage (#3060, RFC 0018 C1).** A lane whose PLAN stage resolves to `codex` now runs `cw codex run --stage plan` instead of parking `codex_review_only`: one read-only `codex exec` turn (`--sandbox read-only -c approval_policy=never`, fixed, no knob, no timeout) returns the plan text and a framed sentinel, and cw does the rest outside the sandbox: gate set B, the Plan Reviewer and Plan Soundness Reviewer as read-only per-role turns, both sign-off markers from clean verdicts only, `.cw/plan-draft.md` and `.cw/plan.md`, a strictly validated cw-stamped sentinel, the `stage.entered`/`stage.errored` events, in-process plan decisions and a best-effort plan or park comment (`review.verdict_comment_*` with `kind: plan`). Two new blocker reasons: `codex_plan_artifact_missing` and `codex_plan_gate_failed`. A resumed draft whose fingerprint the row approved is taken verbatim. The wheel now ships `auto-dev-plan.md` as package data (`cw/data/commands/`). Every codex pre-flight park now carries its own stage's `stage_reached` (IMPL and FINALIZE parks no longer say `stage3_review`). The tracker-MCP dispatch gate and `cw doctor` cover codex PLAN rows. Deferred to #3464 and #3465: resume-round parity, comment-path approval, the operator-authority delta and Stage-0 origin-sync checks.
- **Reconcile now recovers an unbound RUNNING row whose claiming dispatcher is gone, and pages once for one it cannot tie to a worker (#3328, Part B of #2615).** After the existing adoption, the unowned-running sweep parks a row BLOCKED_ON_USER as the new `ReapReason.UNOWNED_RUNNING_ROW` (`signal_only`, one `unowned_running_row` page), or reverts it PENDING under `auto`, when its launch marker proves the claiming process gone, the daemon roster is readable and homes no worker on its worktree, the client is claude-native only and `cw-context.json` ties the row to no session. It records `session.reap_proposed` (`session_id: ""`) first, re-reads every liveness source under `dev_queue_lock`, stops and deletes nothing, charges no unproductive attempt, and acts on at most three rows per tick. A row it cannot confirm (a duplicate row, a session bound elsewhere, recorded for another claim or predating the claim, a naive timestamp, an unreadable context, a non-native executor or an unproven empty roster) gets one `unowned_running_unconfirmed` page and an `?unowned_unconfirmed` advisory note, with no status change. Operator notes: under `auto` an empty roster never reverts, so a lone unowned row on a quiet fleet waits for you; `cw dev-queue wait` exits the park as BLOCKED, not ATTENTION; check the roster and `cw list` before `cw doctor --reap` class 2, which releases a sessionless RUNNING row even while a worker is live; a dispatcher or observer outside the host pid namespace stamps no launch marker and honours no "process gone" verdict.

### Fixed

- **A non-UTF-8 `cw-context.json` no longer aborts the reconcile tick's unowned-running sweep (#3328).** The claim-context read raised `UnicodeDecodeError` out of the sweep; it now reads such a file as an unreadable context.

- **The review-debt dedup listing cap is raised from 200 to 1000, so filing no longer parks `review_debt_unfiled` on a backlog of 200 or more open `review-debt` issues (#3449).** `cw.gh.filing._LABEL_LIST_LIMIT` is now 1000. A page of exactly the limit is still inconclusive and fails closed as `lookup_failed`, so filing without a conclusive dedup is still refused (#3041). The close sweep shares the default and now also lists up to 1000 issues per client. A listing at or above 80% of the limit logs one `cw.gh.filing` WARNING naming the count and the limit; it changes no behavior and emits no event. **Operator note:** cw never closes `review-debt` issues because the backlog is large; pruning a backlog is an operator decision, and the existing close sweep (#3044) still closes only issues whose linked PRs all closed unmerged. A client with 200 to 999 open `review-debt` issues is now swept by the close sweep instead of skipped.

- **`cw doctor`'s `hook-install-python/<client>` now also flags a shared hook whose `INSTALL_PYTHON` is missing or not an executable file, and CLAUDE.md says where hooks are installed from (#3077).** The check stays advisory (`ok=True, warn=True`) and reads only; there is no config key. A `pre-commit` hook that `commit-hook/<client>` already reports as stale is not repeated. The Claude-worker guard (`cw guard-hook-install`) is unchanged and covers Claude-hosted workers only; for codex and opencode workers the doctor check is the control, and it reports after the fact. A runner-agnostic hook-install guard is a separate follow-up.

- **The malformed-sentinel parse warning dedups across dispatch ticks (#1394).** A malformed `AUTO_DEV_RESULT` block logged an identical "did not parse as JSON" WARNING on every dispatch tick through the reconcile scan. The dispatch loop now owns one `warned_blocks` set for the whole run, threaded through the lockless and in-lock sentinel parse sites; it is bounded at 512 keys and cleared in place past that cap, so a still-live block can re-warn once per 512 new distinct keys. `cw start` and `cw doctor --reap` pass nothing and keep the un-deduplicated behaviour. The usage-limit mid-turn parse and the "block discarded: claims ticket_id" warning are not deduplicated yet (follow-up debt).

## [1.94.0] - 2026-11-10

### Changed

- **A red codex fix-loop gate that declares an autofix is autofixed and re-checked in-cycle instead of parking (#3412).** The autofix comes from the `detect-gates` `autofix` field or the new opt-in, exact-name `quality_gates.autofix.<gate-name>` map in `.claude/project-config.yaml` (declared here for `ruff-format`). It is run, then the SAME gate command is re-checked; the cycle parks `codex_fix_gate_failed` only if that still fails, with the original output and pinned edits. The autofix must exit 0, change at least one path and change only paths the cycle already changed, otherwise it is reverted. Success adds the friction token `codex_fix_gate_autofixed`. **Operator note:** a gate with no declared autofix parks exactly as before; the config declaration is fail-closed.
- **Opencode refuses FINALIZE and repair-feedback IMPL rows in pre-flight, and PLAN writes a cw-owned plan marker (RFC 0018 B1, #3059).** An opencode FINALIZE spawn is refused with `finalize_unsupported_backend` before the binary probe, because no real opencode run has verified the claude-native `auto-dev-finalize.md`; an IMPL row carrying `review_feedback` is refused with `repair_entry_unsupported_backend` (#2983 decided fail-closed). The opencode PLAN audit copy ends with `<!-- cw-opencode-plan: <ticket> -->`, which the IMPL prompt reads alongside `plan-spec-reviewed`; PLAN writes no review sign-off. The FINALIZE prompt now carries the same emit-then-frame sentinel text as the doc. **Operator note:** a lane with opencode as its FINALIZE executor now parks every ticket with `finalize_unsupported_backend`; switch `executors.finalize` to `claude-native` and requeue.
- **The mid-turn usage-limit stop leaves `sessions_lock` (#2549, follow-up to #1232).** The `reap_policy: auto` act now persists its session COMPLETED in the locked sweep, queues the daemon stop post-lock, and requeues its row on a later tick once the surface has left the roster (the captured roster, then a fresh fail-closed `roster.json` read). The in-lock `daemon.stop` and the roster poll are gone, and the stop-guard allowlist loses its last in-lock entry. **Operator note:** the auto requeue now lands about one dispatch tick (30 s default) after the stop, not in the same tick.

### Added

- **A codex review lane runs the repo review engine (RFC 0018 A4, #3216).** With `review.engine` set, a codex REVIEW lane reads the skill's new `cw-engine.json` manifest from the default branch (`cw schema show review-engine-manifest`, `cw review engine validate --kind manifest`) and runs every review round in process: the D-13 preflight, one `codex exec` per declared role, then a read-only aggregation turn whose summary cw writes and validates through the shared record core. Every round reviews the full diff; a role or aggregation failure is `agent_block` with the new `engine_role_failed` / `engine_aggregation_failed` friction. The confirm round after a codex engine pass is decided in code and parks as `review_confirm_must_fix` (event `review.confirm_escalated`), and an engine `coverage.*`/`acceptance.*` SHOULD_FIX is now a gating fix on every lane, including `--defer-should-fix`. opencode and local REVIEW lanes refuse an engine-configured row in pre-flight. The review attestation scans codex engine rounds too and names the engine only when a summary backs it. **Operator note:** new blocker reason and disposition `review_engine_unsupported_backend` (`retry_eligible: false`). Migration: a codex review lane on a client with `review.engine` set but no `cw-engine.json` on the default branch used to run the built-in roster with a `cw doctor` warning and now parks as `review_engine_unsupported_backend` (`cause=no_codex_manifest`); add the manifest or remove `review.engine`, then requeue. An all-codex engine lane needs `review.confirm_backend: none` or `codex`; the default confirm is still Claude.

- **`scripts/measure_skill_catalog.py` and a findings doc decompose the skills-catalog share of a worker's fixed baseline (#1834).** The read-only, offline tool compares the skills and commands a repo and home would offer with the `skill_listing` attachment the harness wrote into a real worker transcript, bucketed by source. Operator note: the harness enforces its skill-listing budget, and the `Skill listing over budget` WARN reports the pre-truncation demand, not a violation; real workers are delivered about 30,000 chars. See `docs/skills-catalog-budget-2026-11.md`.

- **A codex review verdict now posts to a non-GitHub tracker through a tracker-IO agent turn (RFC 0018 A2, #3057).** When `tracker_mcp_gate.servers.codex` names the tracker's MCP server and the codex user-layer config enables it, the daemon launches one `codex exec` turn whose only callable tools are the tracker's comment create and list tools, hands it the redacted, marked parts `cw post-comment --emit-only` would write, and verifies the agent's self-attested report (ticket id, comment ids, first/last 200 characters read back). `review.verdict_comment_skipped` gains new `reason` values for a turn that posted nothing (`tracker_mcp_not_enabled`, `mcp_server_unnamed`, `tracker_unsupported`, `plan_refused`, `scratch_unwritable`, `codex_unavailable`, `tool_unavailable`, `turn_reported_failure`), and a new event forwarded by default, `review.verdict_comment_unverified`, reports a post that may be public but is unconfirmed (`public_state`, `posted`, `marker_survived`). The post is best-effort after the result persists: no outcome holds the row, and cw never retries. Whether Linear keeps the hidden marker is unverified; an opt-in live probe ships in `tests/test_tracker_io_live.py`.
- **The codex fix loop runs the repo's quality gates before each fix commit, and the REVIEW result carries its stage facts (RFC 0018 A1, #3056).** The gates from `prep_pr_state.py detect-gates` (resolved like `/prep-pr` Step 2) are pinned at cycle start, on the clean tree and before the fix turn, then run before the commit; a non-zero gate, a gate that dirties the tree, or a missing, stale or failing script parks the new `codex_fix_gate_failed` with the edits pinned under `refs/cw/refused-cycles/`. The codex REVIEW result now stamps `plan_source` (from the task, only with `.cw/plan.md` present), `fork_point_sha` (the `origin/<default>` merge-base) and the fix loop's own `commits`, so FINALIZE no longer reads `none` / `null` / `[]`. The contract manifest moves seven codex cells to `implemented` and re-points the rest of the A1 cells to #3318. **Operator note:** there is no config switch; a client whose `prep_pr_state.py` is missing or stale parks every committing cycle until it is installed, and zero detected gates adds `codex_fix_gates_none_detected` to `friction_highlights`. A slow gate emits the signal-only `codex_fix.gate_slow` event and is never killed: a hung gate holds the review until you stop the codex job and its gate and run `cw spawn close <session> --requeue` (see the dispatch runbook).

- **The contract docs gain `el-begin` / `el-end` ranges, and `cw.contract_manifest.render_stage_prompt` renders a codex stage prompt from them (RFC 0018 A3, #3058).** The scanner pairs the range tags, emits `DocScan.ranges` and four new violation kinds (`range_unpaired`, `range_nested`, `range_id_mismatch`, `range_in_fence`; `tag_reserved_range` is retired), and `strip_doc_tags` drops both tag forms. 91 element bodies in the plan, impl, finalize, `prep-pr` and `ship-it` docs are tagged, with tags only and no prose change. The renderer serves codex plan, impl and finalize, checks a 14-token Claude-only denylist on the whole output, and is pinned by three goldens regenerated with `CW_UPDATE_GOLDEN=1 uv run pytest tests/test_contract_render.py`. The shared `scope_stage` map moves into the package. Nothing consumes the renderer yet; the codex stage runners (RFC 0018 C1-C3) will.

### Fixed

- **A reuse-path quality gate cut off by the foreground timeout no longer disarms auto-merge or regresses the row to IMPL (#3372).** Headless finalize Step 4c.6 (the open-PR reuse path) now classifies a gate call the executor cut off at its foreground ceiling as a timeout, not a failure: it stops at the first timeout, runs no `gh pr merge` of any kind (auto-merge is left as found), and exits `blocked` with `blocker.reason: "gate_timeout"`. The row parks `BLOCKED_ON_USER` at FINALIZE with disposition `gate_timeout`, is not charged an attempt, and gets `pr_url` stamped so a PR that merges on its own releases the row. A gate that exits non-zero, including 124 or 137, is still a failure and stays `agent_block`; the create path (`/prep-pr` Step 7) is unchanged. **Operator note:** the new park is `gate_timeout` (`cw doctor` lists it as an operator-gated park and `--reap` leaves it). Release it by confirming required CI is green at the PR head, running the timed-out gate by hand in the row's worktree with no time limit, running `prep_pr_state.py gate-pass record <gate>` there on a clean tree, then `cw dev-queue requeue <ticket> -c <client>`.
- **The codex fix loop's post-fix quality gates no longer inherit the worker scratch-dir variables and false-fail pytest (#3392).** The gate runner (and the `detect-gates` / `gate-timeout` helper launches) used the dispatch environment, whose `TMPDIR`, `TMP` and `TEMP` are all `<worktree>/.cw/tmp`; under it five existing tests fail on a clean tree, so every fix cycle parked `codex_fix_gate_failed` with nothing committed. The gate environment is now `git_clean_env()` minus `TMPDIR`, `TMP` and `TEMP` (Python's `tempfile` falls back to the latter two when `TMPDIR` is unset), so the platform default applies, as in CI. **Operator note:** gates now run with `TMPDIR`, `TMP` and `TEMP` unset; a gate that needs a project-local tmp dir must create it itself. The worker `TMPDIR`/`TMP`/`TEMP` convention itself is unchanged.
- **Review-debt issues are filed once per ticket at finalize, not once per review round (#3137 follow-up).** The codex loop, the codex confirm round and `cw review converge record-round` used to file each round's new SHOULD_FIX defers immediately. A reviewer rewords a finding from round to round and the dedup key is the finding's text, so one ticket opened 39 issues over six rounds and another 24, including findings a later round fixed. Those rounds now only write the defers to `.cw/deferred-findings.md`; finalize Step 4d item 2a (`cw review debt file`) files them once. The convergence ledger's settled entries gain an additive `last_seen_round` (`schema_version` stays 1; absent means unknown and counts as current), and `cw review debt file` skips an unticketed defer that none of the last two recorded rounds raised (`DEBT_CURRENT_ROUND_WINDOW`), leaving it in the artifact. An absent or unreadable ledger files everything. **Operator note:** `cw review debt file` can now report fewer filed issues than the artifact has entries; the stderr line `debt filing skipped <n> deferral(s) not raised in the last 2 review rounds` names the count. A round with only defers is still not recorded by the codex loop, so a re-raise in it does not refresh `last_seen_round`. The `register_debt_filer` registry is removed.
- **The reconcile tick no longer runs `claude agents --json` under `sessions_lock` (#2550, follow-up to #1232).** The daemon roster is read in a lockless pre-pass into one tick-scoped snapshot, shared by the dirty-check pre-pass and a final refresh after the harvest pass (it re-reads unless a successful read younger than 5 s is held; a failed read is always re-read), and the in-lock code only looks it up. The call's timeout drops from 15 s to 10 s (`CLAUDE_AGENTS_TIMEOUT_SECONDS`). A snapshot 20 s old or older (a long lock wait), or none at all, skips the tick's roster-dependent sweeps (post-guard sweeps, concierge, phantom reap, backstops) rather than act on stale data; a failed or timed-out read is still a daemon outage, as before. The phantom check, concierge recipes 1 and 2 and the `reap_policy: auto` mid-turn usage-limit act also spare a session spawned or resumed within 15 s of the capture, or after it, since its ref may postdate the snapshot (the act leaves its intent and retries next tick rather than closing a worker that is still running). **Operator note:** a tick that waits more than about 10-19 s for the sessions lock now skips its roster-dependent sweeps (logged as `roster_unavailable: cause=stale ...`) and retries next tick.

## [1.93.0] - 2026-11-10

### Changed

- **An opencode PLAN/IMPL session on a repo with no `tracking.primary.system` now blocks with `tracker_tool_unavailable` instead of improvising (#3055, RFC 0018 S3).** cw resolves the tracker and threads it into the prompt; with none configured the prompt says "Tracker unknown". `cw doctor` warns for those lanes (`tracker-mcp/<client>/<lane>/opencode`). **Operator note:** set `tracking.primary.system` in `.claude/project-config.yaml` on every opencode client before upgrading.

- **The tracker-MCP gate's `plugin_id` check now applies to claude-native rows only (#3055).** An opencode or `local` row under a `plugin_id` gate was checked against the branch's Claude `settings.json`, which says nothing about it; such rows are now checked by `servers[backend]` or not at all. Claude-native behavior is unchanged.

- **The codex fix loop's divergence threshold is relative to the size of the original finding's anchor (#2666).** A loop that resolves no originally-found MUST_FIX finding is declared diverging once its cumulative churn passes `min(max(150, 0.5 × the pre-loop diff), max(40, 8 × the originally-found findings' anchor lines))`, so a six-line finding no longer needs 150 lines of growth before the loop parks (the #2590 sequence now parks at 49 lines). The absolute `max(150, 0.5 × pre-loop diff)` stays the upper bound for large findings. The relative term applies only when every original finding has a line anchor; a file-level or unanchored finding keeps the absolute threshold. The park text gains a "Divergence threshold" line, and the `review.fix_loop_divergence_detected` payload gains additive `threshold` and `anchor_lines` keys. **Operator note:** `codex_fix_loop_growth_guard_enabled: false` also turns off the relative term; `codex_fix_loop_stall_cycles` is unchanged. A fix cycle that adds more than 40 lines for a one-line finding and does not resolve it now parks, since tests count toward churn; on a lane with a plan manifest the cumulative growth budget (#2648) usually parks first.

- `ci_failed` from the PR relay workflow carries `payload.workflow_conclusion`
  (`failure`, `cancelled`, ...) instead of `{}` (#3173).
- A `POST /pr-event` with an unknown `event_type` returns 400 with an additive
  `accepted_event_types` list. The `error` key is unchanged (#3173).
- `event_id` is null for every workflow-originated PR channel event until the
  payload-capture follow-up supplies a `source_id` (#3173).

### Added

- **Loud-failure floor for non-Claude backends on non-GitHub trackers (RFC 0018 S3, #3055).** `tracker_mcp_gate` gains `servers` (`{opencode: <server>, codex: <server>}`) and `plugin_id` becomes optional (one of the two is required). An opencode PLAN/IMPL row on a non-GitHub tracker parks `tracker_mcp_gate` before spawn when the user-layer `opencode.json` lacks that server or sets it `enabled: false`; the check is declaration-only and fails open on any other config layer, `OPENCODE_CONFIG*` env var, JSONC file or unreadable file. The `session.needs_attention` payload adds `backend`, and `expected_server` for a non-Claude hit. Codex is not gated; two new events, forwarded by default, make its tracker gaps visible: `review.verdict_comment_skipped` (the verdict was not posted) and `review.operator_context_undelivered` (the review ran without the operator's tracker comments). The opencode PLAN/IMPL prompts name the tracker's read and post operations and emit the new `tracker_tool_unavailable` blocker reason on a missing or failed write. `Review.operator_constraints_source` (additive, no schema bump) records where the codex fix loop's constraints came from. A new `cw doctor` check, `tracker-mcp/<client>/<lane>/<backend>`, reports each such lane, and `tracker_mcp_gate` is now an operator-gated park that `cw doctor --reap` never reverts.
- **The codex fix loop's divergence guard counts findings that cite loop-added code as non-progress (#2665).** A cycle's resolved original findings are now offset by new findings that cite a symbol the loop added (def, class or module-level name) or point at lines the loop added, so a reworded original that cites the loop's own helper no longer resets `stall_streak`. Advisory and park-only: it reuses `fix_loop_diverging` and its growth threshold, adds no knob, and nothing is reverted. A cycle that resolves one original but draws one finding anchored on its own added lines now counts as no net progress, and parks once cumulative growth crosses the threshold.

- **The codex fix loop parks a cycle that adds a second reader for a function a finding says already exists (#2667).** A new `duplicate_reader` guard, hooked into the growth guard (same switch and plan-manifest gate, same `codex_fix_growth_budget_exceeded` reason), parks a cycle uncommitted when it adds a top-level reader, parser, snapshot or loader `def` and an open finding that relates to it says the code duplicates a named function that already exists in tracked source. The park names both functions with `path:line` and recommends reuse. Advisory only: nothing is reverted or committed.

- **Contract element manifest and drift test (RFC 0018 S1, #3053).** 326 contract elements in the 13 command docs now carry a stable id in a single-line `<!-- el: <scope>.<slug> -->` tag. `src/cw/data/contract_manifest.yaml` gives each id a disposition per backend (`claude-native`, `codex`, `opencode`, `local`), citing a code, prompt or doc reference or a ticket. `tests/test_contract_manifest.py` fails on an untagged or unassigned id, an orphan element, an unresolvable reference, or a `Status` / `blocker.reason` value no element covers. The checker lives in the new `cw.contract_manifest` package, and `cw.markdown_fence` gains `classify_lines`. Ticket references are format-checked only, and `implemented` cells are existence-checked only. The authoring rule, "tag every new contract rule", is documented in `docs/headless-contract.md` §4.5.

- **A RUNNING row records which dispatcher process claimed it: `TicketTask.launch_marker`, dev-queue schema v58 (#2615, part 1 of 2).** The claim writes the dispatcher's pid and process start time next to `claimed_at`; spawn success and every status transition clear it. Nothing reads it yet: recovery of RUNNING rows whose launch never bound a session follows under #2615. A pre-v58 row loads with no marker and needs no migration. **Operator note:** restart `cw dev-queue serve` after upgrading; an older in-memory loop does not know the field and drops it on save.

- PR channel schema v1: `message` carries `schema_version`, `kind`, `event_id`,
  `source_id`, `head_sha`, `event_time` and `received_at`, with `pr-channel-event`
  registered in `cw schema`. `docs/pr-channel.md` documents the contract and the
  coverage matrix (#3173).

### Fixed

- **A PR that was green before a release cut can no longer merge its CHANGELOG bullet into the freshly released section (#3190).** GitHub's squash 3-way merges the PR diff and ignores the `union` driver, so a bullet appended low in a subsection merged cleanly into the new `## [X.Y.Z]`. `check_changelog_frozen.py --merge-into origin/<base>` now asks whether merging the PR head into the current base would change a released section, tag-independently; `prep_pr_finalize.py arm-automerge` runs it before any `gh pr merge` call and refuses with `changelog_merge_freeze:`, and the last step of the required `test (ubuntu-latest, 3.13)` CI job runs it against a freshly fetched base. The new `cw worktree changelog-sync --base <b>` repairs the branch with one merge of `origin/<b>` whose `CHANGELOG.md` is main's text plus the branch's own `[Unreleased]` bullets; finalize runs it on a refusal and re-arms once. A PR armed before the cut whose `test` job already finished is still unguarded (documented in the runbook and release playbook).

- **The stage events and the review fix-loop handoff no longer depend on ambient `$CW_SESSION` (#2651, follow-up to #2436).** `cw event record` fills a `stage.entered` / `stage.errored` payload's `session_id` from the nearest `.claude/cw-context.json`; a different value is replaced with a stderr warning. The review fix loop records its handoff with the new `cw dev-queue record-fix-handoff --cycle N --prompt-file PATH`, which takes ticket, client and session id from the context only and refuses a non-RUNNING row. The finalize conflicted-files list moves to `.cw/conflicted-files.txt`. **Operator note:** the `cw` upgrade must land before the updated `.claude/commands` reach client repos (`scripts/install-skills.sh`). An older `cw` has no `record-fix-handoff` (`No such command`) and records stage events without a `session_id`.

- **A finalize regress, or an operator `requeue --stage impl --regress` from review, no longer parks an IMPL row on its own open PR (#3248).** A row that had reached review or finalize and is regressed back to IMPL is released by the open-PR duplicate-work gate at its first claim, so it stops needing a manual default-branch merge and `requeue --stage review`. The exemption holds until the first successful spawn after the regress. Fresh or re-added rows, IMPL rows that never reached review or finalize, and PLAN rows still park.

- **A refused codex fix cycle pins its edits under `refs/cw/refused-cycles/` and resets the worktree to HEAD (#2967).** Every park that does not commit saves the cycle's edits to a ref, emits `codex_fix.cycle_preserved`, and runs `git reset --hard HEAD`, so a plain requeue starts clean. The park names the ref; recover the edits with `git stash apply <ref>`. Refusals that predate the cycle (`codex_fix_dirty_start`) never reset. **Operator note:** the reset drops the cycle's uncommitted edits from the worktree; the pinned ref is the only copy, so clear it with `git update-ref -d <ref>` only after the edits are kept or discarded.

- **Plan-stage settled-marker ids are round-qualified, the last-evaluated fingerprint settles on every outcome, and the park comment says how to answer (#2626).** A `plan-stage-settled` marker id now carries the park's ordinal when the park is not the first (`R2.A1`, `R3.P2`), so item 1 of round 2 is no longer read as already settled by round 1's `A1`; round-1 ids stay bare and every existing id keeps parsing as round 1, and `cw.plan_fingerprint` strips the new form. The `plan-stage-last-evaluated` fingerprint is now also persisted on AUTO-CONTINUE and on the stub check's hard-EXIT, resetting `N` only on a genuine tracker-state delta and never incrementing it, so an unchanged AUTO-CONTINUE round no longer lets a stale fingerprint reset the round cap. The consolidated park comment gains a `### How to answer` section, shown only when a resolutions source is binding, that tells the operator to reply with a superseding marker comment (or edit the body section, or run `cw dev-queue resolve`) without printing the literal resolutions marker. **Operator note:** the ordinal is the position among the ticket's `## Pending Verification Scan` comments, so deleting an old park comment shifts later ordinals; a shifted item can be re-raised once.

## [1.92.0] - 2026-11-10

### Added

- **The shared `~/.cw/tmp` fallback worker TMPDIR now has retention, a disk-pressure probe and a doctor check (#2682).** A dispatch-loop post-tick step sweeps `~/.cw/tmp` on its own interval (`worker_tmp_fallback_retention_interval_minutes`, default 60). It removes files and symlinks whose newer of mtime and ctime is older than `worker_tmp_fallback_retention_days` (default 7), and empty directories that were stale at scan time. It never removes the root, never follows a symlink, and skips entries on another device. On Linux, anything a live process holds open or as its cwd, and that path's ancestors, is protected, and a unix-socket file is never removed whatever its age. Where `/proc` is unreadable it falls back to age alone, and the status record says so. Each run is capped at 5000 removals. Retention is on by default; set `worker_tmp_fallback_retention_enabled: false` to disable it. It is not a `reap_policy` act. The new `worker-tmp-fallback` doctor check reports the mount's free GB and inodes, its tree size, and the last retention run. Disk-pressure events gain `disk_gb_mount` and `disk_inode_mount` keys (additive).
- **`cw orchestrator-start` subscribes its session to `cw-operator` per session, with the client inferred from the working directory (#3170).** The launcher writes a client-scoped `cw-operator` MCP config to `<state_dir>/orchestrator/<session_id>.mcp.json` (the shape of `config/cw-operator-events.mcp.json.example`) and launches with `--mcp-config <file>` plus `--dangerously-load-development-channels server:cw-operator`, replacing `server:cw-pr-events`. `--strict-mcp-config` is not passed and the repo `.mcp.json` is not touched. `cw spawn close` removes the file. When the channel server does not answer at launch, a stderr warning names the `cw queue-channel serve` command and the session still starts (it falls back to the `cw orchestrate watch` Monitor). Without `-c`, the client is the one whose workspace, repo or dispatch-worktree base contains the resolved cwd (`client inferred from <cwd>: <name>`); a tie or no match refuses with a "pass -c <name>" message, and a nested match uses the more specific client with a warning. The cw-orchestrator agent now reads `cw-operator` tags and relays attention events it has no table row for. **Operator notes:** `orchestrator-start` no longer falls back to the first configured client, so run it from inside the client's tree or pass `-c`. Re-run `scripts/install-skills.sh` to refresh the installed `~/.claude/agents/cw-orchestrator.md`, which still describes `cw-pr-events` tags until reinstalled. A resumed orchestrator (`cw resume`) does not regain the channel.
- **Per-role codex sandbox mode is a resolved config knob (#1767).** A `backend: codex` review stage config takes `reviewer_sandbox_mode` (`read-only` only until reviewer mutations are audited and reversible) and `fix_sandbox_mode` (`workspace-write`, the default and only accepted value), resolved lane > client > default like `model`. Defaults are unchanged. The filesystem-capability probe follows the reviewer mode. `danger-full-access` is not accepted. See "Codex Sandbox Mode" in `config/CONFIG_REFERENCE.md`. The live-contract suite gains `TestApprovalOverrideLive`, run by hand or through the dispatch-only `nightly-codex.yml` workflow.

### Changed

- **Codex stage sessions record their stage's purpose, and the codex executor takes a `--stage` (#3054).** A codex session now records `plan`, `review` or `finalize` instead of `impl`, and `cw codex run --stage` accepts every pipeline stage. Only `review` has a codex executor; the others exit non-zero naming it (impl keeps its #1550 text). The crash-recovery gate is stage-aware: a committing stage (`impl`) may sit on a descendant of its baseline, while the others still must match it exactly. `codex_background.py` moved its lane-config resolvers to `cw.codex_lane_config` and its stage-neutral completion scaffolding to `cw.codex_stage_completion`; names unedited tests import stay re-exported. **Operator notes:** the exact schema-v19 downgrade gate, archive, backup and recovery procedure is in `config/CONFIG_REFERENCE.md` under “Downgrading to a pre-#3054 build”; it refuses until every `plan`/`review`/`finalize` session is terminal and unbound. `find_session(client, "impl")` no longer matches a codex review session. `auto_purposes: [review]` (and `plan`, `finalize`) now validates, as `orchestrate` and `fix` already do; they are never auto-selected.
- **The disk-pressure gate also probes the `~/.cw/tmp` mount when it differs from the worktree-base mount (#2682).** Pressure there holds every client PENDING, since the fallback dir is shared. Its WARN line names the fallback mount. The existing global `disk_pressure_gate_enabled` bypass still applies. **Operator note:** a full home mount that holds `~/.cw/tmp` now holds all clients PENDING, not only the client whose worktree base is full; an inode-exhausted shared fallback mount also raises the per-client `host_tmp_exhausted` attention page for every client.
- **Every cw-launched `codex exec` passes `-c approval_policy=never` (#1767).** Reviewer roles, fix cycles and the capability probe now carry the pair right after `--sandbox <mode>`, so their argv changes by those two tokens. An escalated write that a host's `approvals_reviewer = "auto_review"` used to auto-approve out of the sandbox is now denied; a denied fix exits 0 with no changes, and the fix loop's "produced no changes" WARNING names the denial. Not configurable; `~/.codex/config.toml` is never read or edited, so interactive `codex` is unaffected. **Operator note:** re-run the live probe after a codex CLI upgrade (see "Codex headless approval override" in `docs/dispatch-runbook.md`).

- **Step 2.5 gate release is bound to its claim's generation, and the absent-owner-record rule is decided (#2676).** `gate_key.py --claim` prints a per-claim generation on stdout, the setup fence captures it as `GATE_GEN=$(exec python3 ...)`, and the cleanup releases with `--release --generation "$GATE_GEN"`. A release removes the owner record only when it names this shell and carries that generation, so an older claim's cleanup cannot remove a newer claim's record in the same shell. `--generation` is required for `--release` and rejected elsewhere; a legacy record without a generation never matches a release. A gate path that exists with no owner record stays treated as unowned (decision recorded in `gate_key.py` and both Step 2.5 copies; gates 2-4 claim-coverage hardening is filed as follow-up debt). **Operator note:** re-run `scripts/install-skills.sh` so `~/.claude/scripts/gate_key.py` matches; a stale cached command doc that calls `--release` without `--generation` gets exit 2 and leaves the record, which the next claim takes over.
- **Live channel notifications now carry the durable `offset` (#3171).** Each live item on `cw-pr-events`, `cw-queue-events` and `cw-operator` is the same record replay returns, so `params.data.offset` is present and equals the on-disk offset. Live fan-out runs inside the log's write lock, so live order matches offset order. **Operator note:** a cursor is the next offset to read; a consumer that acks should ack `N + 1` after its own durable acceptance of offset `N`. The wire shape is pinned in `docs/event-channel-wire-contract.md`.
- **`cw spawn close` and the dead-process harvest share one staged-result routing primitive (#2704).** `route_emitted_result` in `cw.reconcile.emitted_result` replaces two separate implementations; the close path now also rescues a parked row (BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF) still carrying the session id, and a BlockedResult that lands the row FAILED completes the session. **Operator note:** closing a session whose worker emitted a result now records `SENTINEL_RACE_MISS` when the row is already terminal. Spawn close still cancels on a consumed result and on a stage mismatch (no page), as before.
- **The in-window stale-clean dirty capture routing RUNNING -> PENDING is accepted, with the reasoning recorded (#2671).** ADR-0006 Amendment (#2630) gains an "Accepted residual" bullet. The post-lock re-verify and a shorter max age were weighed and rejected there. The two residual assertions in `TestStaleCleanCaptureDestroysNothing` now read as accepted. No behavior change.
- **`cw orchestrate start` and `cw orchestrate run` warn when they default to the first client (#3170).** Without `-c`, both still pick the first configured client, and now print `warning: no --client given; defaulting to <name>` on stderr. `--json` stdout is unchanged.

### Fixed

- **The leaked-worker sweep stops an unrecorded roster worker only when it is evidenced orphaned (#2670).** A worker that no cw session names is stopped only once its roster `startedAt` is at least 180 s old (`LEAKED_WORKER_GRACE_SECONDS`) and its `cwd` is strictly inside a configured client's cw worktree base. A terminal-session leak is still stopped unconditionally. This closes the `spawn_bg` race, where a just-spawned worker not yet recorded was stopped. **Operator notes:** a non-cw `claude --bg` worker and a young `spawn_bg` worker now survive the sweep. An unrecorded worker with no `startedAt`, a non-cw cwd, a cwd outside every configured base, or an unreadable `clients.yaml` is spared and stays on the roster until `claude stop <short_id>`. `cw doctor` shows only evidenced leaks. The #2590 fix-loop hold and the #2715 lost-record park now clear about three minutes after launch instead of one tick.
- **`/ack` on the PR, queue and operator channels validates its cursor (#3172).** The shared `EventBus.ack_offset` now rejects a blank or non-string `client_id` and a non-integer, bool or negative `offset`, and writes the cursors file before updating memory so a failed write cannot leave the cursor ahead of disk. A duplicate or regressing ACK is a no-op that returns the effective cursor. **Operator notes:** an ACK beyond the next-offset frontier is now a hard 400 `{"error": ...}` with no deprecation window; the 200 body gains an additive `cursor` field; the queue `/ack` and operator `/operator/ack` endpoints change the same way. `/ack` cannot rewind or repair a persisted cursor that is too high, so recover by editing the channel's cursors file and restarting (an operator rewind/repair command is tracked in #3209). See runbook section 10.5.
- **A reviewer that returns no findings frame is re-prompted once before it parks (#3096).** Reviewer prompts and agent specs now name the `REVIEW_FINDINGS` empty frame as the only clean result, and a frame-less response gets one same-role re-prompt via `cw review workspace record-reprompt` before it is recorded as failed.
- **Gate-key hardening follow-ups (#2673, from #2436's plan review).** Same-shell re-entry now takes over even on a host whose `ps` start time does not match the expected layout (the token-layout check runs after re-entry); the gate cleanup function ignores INT/TERM while it runs, so a second signal cannot abandon the removals or the owner release; the live-run, foreign-host and foreign-pid-namespace refusals bound recorded fields with `repr(x[:40])`; the claim lock is opened with `O_NOFOLLOW`; and three test pins are hardened (skip keyed on platform, ruff diagnostic no longer pinned by prose, one shared gate 2 slicer). No `src/cw` change.

## [1.91.0] - 2026-11-09

### Changed

- **`cw dev-queue resolve` caps a row's recorded resolutions at 256 KiB in total (#2727).** An append that would take the row's stored resolutions past 256 KiB (UTF-8 bytes of entry text; the per-entry cap stays 64 KiB) is refused with nothing recorded and no requeue. The refusal names the consolidation route: `remove`, `add`, let the plan stage re-park, then `resolve`. A duplicate of the latest entry is still accepted. A row already over the cap still delivers its whole list and cannot append. While the row's resolutions list is non-empty, an `<!-- auto-dev-preflight-resolutions -->` tracker comment is ignored as a mirror, so the comment channel works again only after `remove` plus `add` empties the list. Delivery is unchanged and there is no schema bump.

### Added

- **Attestation deferrals carry their review-debt ticket links (#3094, RFC 0017 III1).** Each `AttestationDeferral` gains a `debt_key` join key, set at settle time from the verbatim summary. Its `ticket_id` and `ticket_url` are filled from the row's review-debt records at build time and re-filled whenever `cw review debt` records land (`review.attestation_recorded` with `refresh: true`). Links stay null until a record has a ticket. The attestation's identity, head, counts and strength rule are unchanged. **Operator note:** a running worker keeps the links in its spawn-time cw-context; the next spawn sees the refreshed ones.
- **Merged PRs now auto-enqueue their review-debt tickets into a debt lane (#3045, RFC 0017 III3, D-8).** Set `review.debt_autoenqueue: {lane: <name>}` on a client, and the lane must be declared under `lanes:` (checked at config load). When a PR merges, each qualifying debt ticket becomes one PENDING row in that lane at stage plan, through a strict add that never mints a sibling row. Off by default, not retroactive (the first run is forward-only), and `cw lane rm` refuses to remove the named lane. Two new audit events, `review.debt_enqueued` and `review.debt_enqueue_skipped`, record each outcome. The one-level rule skips a debt ticket whose parent already sits in the debt lane. See `docs/dispatch-runbook.md` "Review debt auto-enqueue" and CONFIG_REFERENCE "Review Debt Auto-Enqueue".
- **Confirm routing over a repo review engine pass (#3042, RFC 0017 I3, D-5, D-6, D-9).** On a claude-native client with `review.engine` and a `codex` confirm backend, the independent confirm round after a clean engine round is now decided in code by `route_engine_confirm`, never adjudicated: a new MUST_FIX, or a never-deferrable `coverage.*`/`acceptance.*` SHOULD_FIX, stops the ledger with `stop_confirm_must_fix` / `confirm_must_fix` (no fix cycle charged, above every other stop) and parks the row as the new public `blocker.reason: review_confirm_must_fix`; every other SHOULD_FIX is deferred and filed as review debt by `cw review converge record-round` (new `-c/--client` and `--ticket`) through the III1 filing path before the ledger save, and the round converges. `record-round` sets the additive `RoundRecord.engine` flag on an engine-only loop round (`schema_version` stays 1), refuses a findings-form confirm payload after an engine pass, and records the new `review.confirm_escalated` event on a park. `cw dev-queue approve --override-must-fix` now also releases the confirm park, reading the parked round's saved verdict and converging the ledger. **Operator note:** to ship past the findings run `cw dev-queue approve <T> -c <C> --override-must-fix --reason "<why>"` then `cw dev-queue requeue <T> -c <C> --stage finalize`; for a real defect, or a park caused by a never-deferrable finding, run `cw dev-queue requeue <T> -c <C> --stage impl --regress`.
- **Per-cause breakdown of worker sessions that end with no result (#2840).** `cw event session-outcomes` (`--days N`, default 14; `-c/--client` repeatable or comma-separated; `--samples N`; `--json` with `schema_version: 1`) counts spawned worker sessions against `session.result_emitted` and buckets the rest by cause (first match wins). It is read-only. An advisory `cw doctor` check `session-outcomes` reports the 7-day rate and largest cause; it never warns on the rate, and warns only when the inbox cannot be read. **Operator notes:** the lookback is bounded by inbox retention and `cw event prune`; the `late_sentinel_superseded`, phantom-versus-crash and `completed_no_result` buckets are heuristics. See `docs/dispatch-runbook.md`, "Reading the no-result session breakdown (#2840)".
- **PR-body review sign-off section (#3043, RFC 0017 II2).** With `review.attestation.pr_section: true`, finalize writes a head-pinned `## Review sign-off` section into the PR body through the new `cw review signoff render` (`--pr-head` must equal HEAD and the verifier must be valid). The section carries the engine, backend, attested head, outstanding counts, risk, acceptance, accepted-debt links (from the deferred-findings artifact) and overrides; stale sections are stripped on a skip. Contract: `docs/headless-contract.md` section 13.7.
- **Review-debt tickets are filed at deferral time (#3041, RFC 0017 D-7).** `cw review adjudicate` (new `-c/--client` and `--ticket`, defaulting from `.claude/cw-context.json`) now files one ticket per ticketless `defer` entry after it writes the verdict and artifact, and a filing failure never changes its verdict or exit code. The new `cw review debt` group has `file`, `emit`, `record` and `link-pr`: finalize Step 4d re-files once (`file`) and links the tickets to the PR (`link-pr`), and a Linear client emits payloads, files them through MCP and reports the IDs back with `record`, which checks the ID shape only. A deferral still unticketed after the re-file, or a failed `record`, exits `blocked` with the new `review_debt_unfiled` blocker reason (`retry_eligible: true`). Each `DEFERRED-REVIEW-FINDINGS` entry gains an optional last `ticket:` line that Step H3 skips. Five new audit events (`review.debt_filed`, `_deduped`, `_filing_failed`, `_emitted`, `_verify_failed`). **Operator notes:** GitHub filing is opt-in per repo through `tracking.primary.auto_create_issues: true` in `.claude/project-config.yaml` (absent or false means emit-only); `/setup` now writes the real `tracking.primary` nesting; a PUBLIC repo with `true` publishes redacted finding text unreviewed. The dev-queue schema is now v57 (new `review_debt` row list, no migration step).
- **`cw dev-queue serve` now closes review-debt tickets whose PR closed unmerged (#3044, RFC 0017 III2).** At most once per 600 seconds the dispatch loop lists each GitHub-tracked client's open `review-debt` issues and closes, as not planned, every issue whose `cw-review-debt-pr` markers all name PRs that were closed without merging. The close and its redacted, agent-marked comment are one `gh issue close` call. An open, merged or unreadable PR, a malformed URL or a PR from another repo leaves the issue open; a failed close is retried on the next sweep. Two new audit events, `review.debt_closed` and `review.debt_close_failed` (rate-limited). Filing dedup changes with it: a debt ticket recorded on the dev-queue row now counts only while it is still OPEN (one `gh issue view --json state` read per hit), so a closed ticket no longer swallows a new deferral of the same finding, and the refiled ticket starts with no PR link. **Operator notes:** on by default and GitHub-only (`github-issues` trackers; Linear is never touched, and `auto_create_issues` does not gate it); set `review_debt_close_enabled: false` in `orchestrator.yaml` to turn it off. A client with 200 or more open `review-debt` issues is skipped with a WARNING (no pagination). Closing a debt ticket by hand while its deferral is still recorded means the next re-file files a fresh one.
- Head-pinned review sign-off attestation on the dev-queue row and in `queue_metadata.review_attestation` (cw-context v20, dev-queue v56), the `cw review attestation check` verifier and the `review.attestation.renumber_patterns` setting (RFC 0017, #3040).
- **`cw dev-queue serve` now prunes old terminal sessions out of `sessions.json` automatically (#2965, the pruning half of #2637).** After each tick the loop archives COMPLETED/TIMED_OUT sessions older than the cutoff to `sessions.<date>.json`, oldest first and at most a per-run cap, using the same selection as `cw session prune` (which stays the manual path). ACTIVE/IDLE sessions, sessions with any dev-queue row for their ticket, and the session behind any row's `session_id` are never pruned. A run that prunes something emits one `sessions.auto_pruned` event, and the new advisory `cw doctor` check `sessions-auto-prune` reports the last run. **Operator note:** on by default. Defaults are 30 days, 500 sessions per run and one run per 60 minutes (`sessions_auto_prune_age_days`, `sessions_auto_prune_max_per_run`, `sessions_auto_prune_interval_minutes` in `orchestrator.yaml`); set `sessions_auto_prune_enabled: false` to turn it off. `cw session prune --json` gains `cutoff`, `capped`, `bytes_before` and `bytes_after`, and a prune with nothing eligible no longer rewrites `sessions.json`.
- **`cw dev-queue status` now shows FAILED tickets (#2406).** The table gains a `FAILED` column between `CANCELLED` and `NEEDS_ATTN`, and failed tickets appear in the default `TICKETS` list; before, a `failed` row appeared in no column and the ticket seemed to vanish. `status --json`, `tasks --json`, `--all` and lane occupancy are unchanged. FAILED rows now stay in the default `TICKETS` cell until pruned or requeued, and the text table has one more column, so a script that splits it by position past `CANCELLED` needs updating (use `cw dev-queue tasks --json`). The reconcile paths already release the session of a row that lands failed/abandoned (idle sweep, #2482), and a headless worker cannot spawn a named teammate (#2688). Whether the Stop-hook path can strand a lane slot is tracked in #3084.

### Changed

- Internal: `cw dev-queue resolve --post` and `approve --post-marker` now share one tracker-posting policy (tracker gate, `gh` working directory, post-outcome echo) in `cw.cli.dev_queue._tracker_post`; no behavior or output change (#2732).
- **`load_state()` and the pure-read commands no longer copy a legacy `sessions.json` to `.sessions.json.0.x-backup` (#2951).** The copy now happens on the first `save_state`, from the true pre-migration bytes, and still runs at most once. **Operator note:** a host that only polls a never-migrated file gets no backup until something writes it.
- **Under `review.convergence: clean`, `cw dev-queue approve --override-must-fix` now converges a ledger parked by a dirty Claude confirm round (#2834).** Before, every non-converged ledger was refused, so a confirm round that found MUST_FIX could not be shipped past even with an explicit operator override. When the ledger's last round is a dirty `confirm` round at the overridden commit (in progress, or stopped for any reason including `max_cycles`) and that round's saved verdict raised every overridden finding, the override settles each finding as an operator `defer` entry, marks the round clean and records the override in the ledger's new `confirm_overrides` list. The history comment shows the round as `clean (operator override)` with an audited section, `cw review history` adds an `override` to that round, finalize friction adds `confirm_overridden`, `ticket.approved` gains a `ledger_override` key, and one `review.finding_settled` (`DEFERRED`) is recorded per finding. **Operator notes:** the `defer` entries silence the same finding in later rounds of this ledger, as `operator-settle` does. A loop-round park, a missing saved round verdict and a `coverage.*` / `acceptance.*` finding are still refused. If the ledger save fails after the row is stamped, `verify-tip` still parks; rerun the same command.
- Internal: removed the unread `ReconcileReport.phantom_session_names` and the phantom-name accumulator behind it; no behavior change (#2956, #2938).
- Internal: the sign-off redaction CLI test no longer depends on `TMPDIR` length; its reason is split so each value stays under the 200-character cap (#3140).
- **Text-mode `cw dev-queue status` is delisted from the GUIDE pure-read list and is no longer claimed as a pure read (#2955).** Its `Commit hooks:` block (#2973) runs a bounded `git rev-parse` for each client that declares commit-stage hooks, so `cw guide` now lists only `cw dev-queue status --json`, `tasks` and `show` as pure reads and names the text form under "Not pure reads, do not poll"; the command itself is unchanged. **Operator note:** poll `cw dev-queue status --json`; running the text form by hand (for example in Orient) is unaffected.

### Fixed

- **Codex and opencode SHOULD_FIX deferrals are filed as review debt (#3137).** A codex loop round and a Claude confirm round recorded their SHOULD_FIX findings as non-gating `defer` on the ledger but never filed them, so only `cw review adjudicate` and the engine-confirm path reached the filer. The codex lane now files each new defer at record time, before the ledger commit, and `cw review converge record-round` files the non-engine defers it records (skipping keys already in the session artifact; silent outside a cw session unless `-c`/`--ticket` is given). **Operator note:** a codex defer now needs a `gh` filing run (or an unticketed artifact entry for finalize Step 4d to re-file) like any adjudicated one; GitHub filing stays opt-in through `auto_create_issues`.
- **The review engine's summary now reaches the review sign-off attestation, and engine deferrals dedupe by fingerprint (#3108).** `attest_review_exit` finds the engine round's `summary.json` under the task worktree's `.cw/review-engine/` by the reviewed head (the call sites hold no round id) and passes it to the builder, so an engine-backed attestation carries `engine`, `acceptance`, `risk`, `gate_signals` and the summary's counts. A missing or invalid summary on an engine-configured claude-native client downgrades to a ledger-only attestation (`engine: null`) with one INFO log line, `review attestation engine evidence unavailable`; a summary that contradicts the clean claim still withholds it (`engine_mismatch`). Codex and opencode lanes are unchanged, and there are no new skip tokens. Engine deferrals now file under `engine:<fingerprint>` (`engine:h:<32 hex>` for a fingerprint outside the marker-safe charset), so a reworded re-raise dedupes onto one ticket; the deferred-findings artifact gains optional `fingerprint:` / `rule_id:` lines and the filed ticket names the rule. **Operator notes:** an engine deferral filed before this change and re-raised after upgrading may be filed once more under the new key. A reworded duplicate entry stays unticketed in the artifact until the next `cw review debt file`, which links it to the existing ticket without filing.
- **Test fixture deferrals no longer leak into a real `.cw/deferred-findings.md` and get filed as review-debt tickets (#3113).** `cw review adjudicate` without `--deferred-findings-out`, and `cw review debt file` / `emit` without `--deferred-findings`, now use the default artifact only inside a cw session (a `.claude/cw-context.json` naming a ticket at the git toplevel, where the artifact now lives); outside one they read, write and file nothing and print friction `debt_filing: skipped_no_session`. All three refuse to file an unticketed entry naming the suite's fixture path `src/cw/foo.py` (friction `debt_filing: refused_fixture_entry`, exit 0). A new autouse test guard refuses any unit-test write under the checkout's real `.cw/`. **Operator note:** a manual `cw review debt file -c <client> --ticket <id>` recovery run outside a worktree session now also needs `--deferred-findings <path>`.
- **`/auto-dev-review` no longer silently discards mechanically rejected findings below MUST_FIX (#2008).** Checkpoint 3a used to drop every `.rejected` finding whose severity was not MUST_FIX while logging "Review clean". It now appends a `mechanical_rejections_below_must_fix: <N> (...)` count line and up to 5 `rejected_below_must_fix:` detail entries (then `+<K> more not shown`) to `friction_highlights`, qualifies the "Review clean" and disposition log lines when N is above 0, and adds an informational sub-section to a posted blocking-findings comment. The findings are never bucketed, never reach the fix loop, and do not change `health.recommendation` or any gate.
- **A release commit's Release Tag run is no longer cancelled by its job timeout or replaceable by a later push to main (#3088).** v1.90.0 did not tag because the serial quality gate hit the 15 min job limit. The gate now runs `pytest -n auto`, the timeout is 30 min, and the concurrency group is per commit (`release-tag-${{ github.sha }}`) with an explicit `cancel-in-progress: false`. **Operator note:** recover a cancelled run with `gh run rerun <run-id>` before `scripts/release.sh`; see the release playbook.

## [1.90.0] - 2026-11-08

### Added

- **Dispatch refuses to start a finalize worker for a large-tier ticket whose review approval is not valid (#2773).** A PENDING FINALIZE row whose tier is `large` on the row (`scope_hint` or the stamped scope tier) is now checked at claim time against the predicate finalize Step 4.0 applies. That predicate is one shared function (`cw.review_approval`) behind the new `cw review check-approval --tier <small|large>` command, which Step 4.0 now calls. A missing or stale approval, or an unreadable branch head, parks the row BLOCKED_ON_USER with disposition `review_approval_gate` and spawns no worker. A git timeout or error defers the claim for up to five ticks first. **Operator notes:** always on, no config key. Release a park with `cw dev-queue requeue <T> -c <C> --stage review`; a plain finalize requeue re-parks. A lane whose pipeline has no `review` stage is not gated (that release is refused there): Step 4.0 in the worker parks it and the review-less `approve` release (#2779) applies. Step 4.0 now needs a `cw` on PATH that ships `review check-approval` (the first release after 1.89.0 that carries this entry): on a missing or older `cw` every large-tier finalize parks `unreadable` ("cw is missing or older than this command"), so upgrade cw on every worker host first. The delegated `/ship-it` child needs the same `cw` in blocking mode too. Rows with no tier on the row are not gated at claim, and an approval invalidated after the claim is not caught (`arm_automerge` is unchanged).
- **A conflict-resolution merge of the default branch is reviewed over the resolution alone (#2980, ADR-0022 amendment).** `cw review converge delta-confirm --ticket-id <T> -c <C>` reviews only what the resolver did in the one default-branch merge after the last clean round that git would not write itself: the diff from the tree `git merge-tree --write-tree` writes for its parents (conflict markers left in) to the merge commit's own tree, with the branch's own hunks in those files as context. It runs one pass on the ledger's independent confirm backend, on every loop backend, and records a `kind=delta` round itself; a clean round moves `last_clean_sha` to HEAD and findings reopen the loop. `verify-tip` adds `delta_confirm_eligible: true` and `resolution_files` when a `not_textually_clean` move can be reviewed that way (`finalize` never does), and finalize Step 4.0b runs `verify-tip`, then `delta-confirm`, then `verify-tip` again as the sole decider. More than one resolution merge, an own commit, an empty resolution and a resolution that adds a conflict marker are refused, and a full review round stays the fallback. **Operator note:** there is no new config key; the resolution round is on wherever `review.default_merge_tolerance` is on (the default in clean mode), and `review.default_merge_tolerance: false` forces a full round for every merge.
- `review.engine` client setting and the cw-owned review engine summary schema, with `cw review engine validate` (RFC 0017, #3036).
- **A repo's own review skill now runs as the Claude-native review round engine (RFC 0017, #3039).** With `review.engine` set, the Claude-native review stage no longer spawns the built-in reviewers: `cw review engine preflight`, `materialize` and `record` run the default-branch copy of the skill inline and record its validated summary as the `Repo Review Engine` round, with engine findings keyed by fingerprint and never rejected. `cw review converge config` reports `engine` and `engine_error` for the Claude-native backend, `cw review adjudicate` gains `--ledger`, and `cw review converge operator-settle` gains `--outcome reject|defer` (the default stays `reject`; a defer emits `review.finding_settled` with outcome `DEFERRED`). The `.claude/cw-context.json` schema is now 19 and the dev-queue schema is now 55. **Operator note:** a branch that edits the engine skill or one of its `guarded_paths` parks as `review_engine_modified`; inspect the head, run `cw review engine allow --ticket <T> --head-sha <sha> --reason "<why>" -c <C>` (recorded as `review.engine_allowed`), then `cw dev-queue requeue <T> -c <C>`. Defer an engine MUST_FIX you accept with `cw review converge operator-settle <file> --ticket-id <T> -c <C> --outcome defer --reason "<why>"` and requeue; `cw doctor` now warns (`review-engine/<client>/<lane>`) for a non-Claude-native review lane of a client with an engine, since that lane keeps the built-in reviewers.

### Fixed

- **`.claude/scripts` git launches strip `GIT_*` before running (#3078).** `check_changelog_frozen.py`, `check_not_main_checkout.py`, `prep_pr_state.py`, `prep_pr_finalize.py`, `gate_key.py` and `review_monitor_lib/shell.py` inherited the caller's environment, so run inside a git hook they answered for the hook's repository (its `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`) instead of the one they were pointed at. Each now passes `os.environ` without `GIT_*`, the rule `cw._git.git_clean_env` applies. The rest of #3078 is test-only: the unit tier now refuses unmocked launches of gh, claude, codex, opencode, uv and pre-commit, and test-side git goes through a sandboxed runner.
- **Dispatched workers can no longer install hooks into the shared `.git/hooks`, and pre-push is no longer a default hook type (#3076).** A new PreToolUse command, `cw guard-hook-install`, is the fourth command on every Claude worker's Bash matcher: in a headless worker it refuses `pre-commit install` and `pre-commit uninstall` (exit 2), whose hook pins `INSTALL_PYTHON` to the worker's soon-deleted venv for every worktree, and names the operator action instead. `.pre-commit-config.yaml` now sets `default_install_hook_types: [pre-commit]`, so a plain `pre-commit install` writes the commit hook only and the diff-cover pre-push hook is opt-in (`--hook-type pre-push`). That hook now unsets `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE` before pytest, since git exports `GIT_DIR` into a pre-push hook run from a linked worktree. A new advisory `cw doctor` check, `hook-install-python/<client>`, warns when any shared hook's `INSTALL_PYTHON` lies inside a dispatch-worktree base. **Operator notes:** no config key. Remove an already-installed shared pre-push hook by hand (`rm "$(git rev-parse --git-path hooks)/pre-push"`) and reinstall the commit hook only, from the main checkout, with `uv run pre-commit install --hook-type pre-commit`. Existing worktrees pick up the guard on their next spawn. Codex and opencode runners write no `settings.local.json` and are not guarded.
- **CLAUDE.md gate 10 and the pre-push diff-cover hook run pytest under xdist (`-n auto`) (#3070, #2999).** A serial non-integration run outgrew the 600s foreground Bash cap, so headless finalize regressed on a green suite. Coverage flags, both per-tree floors and the diff-cover threshold are unchanged. Gate 11 (integration) stays serial, matching CI. **Operator note:** needs `pytest-xdist` (already a dev dependency); a stale venv needs gate 2 (`uv sync --locked --dev --extra mcp`) before gate 10 runs under `-n auto`.
- **A fix cycle whose commit a content lint hook rejects gets one bounded repair turn before parking (#2987).** A rejection that names a changed file (for example a ruff `E501`) now re-invokes the fix agent once with only the redacted hook output as the task, then re-measures and recommits under the same growth, scope and fence guards. Commit-msg hooks, secret scanners, missing hook binaries and rejections naming no changed file park as before with no repair turn. A failed or re-rejected repair parks `codex_fix_hook_failed`, and the park's details now say whether a repair turn ran. **Operator note:** no config key; `git commit --no-verify` is never used.
- The orchestration skill's `ci_failing`, `merge_blocked` and `merge_gate_blocked` entries no longer HOLD: they route by row status (COMPLETED red: `recover-red-pr`; COMPLETED DIRTY: repair recipe or plain merge then `--from-completed`; parked: `requeue --stage impl --regress`; merge gate: merge or close the blocking PR, then plain `requeue`), and the runbook sections agree. The existing-row worktree-routing limitation is stated precisely and tracked in #3026 (#3019, #2933).
- A dev-queue row's `review_feedback` is now cleared whenever it leaves IMPL, whoever attached it (operator file, adoption repair routing or `recover-red-pr`), so a later IMPL entry such as a finalize self-heal regress no longer parks on `review_feedback_stale`; the pre-dispatch gate's feedback release now applies to an IMPL-stage row only (#3018). The fix is prospective: a row written before it that already sits at REVIEW or FINALIZE keeps its old feedback and, if regressed to IMPL, needs `cw dev-queue requeue <T> -c <C> --stage impl --review-feedback-file <fresh.json>`.
- A `repair_changelog_conflict` repair of a clean-mode PR now carries the review ledger across the rebase when every branch commit is provably unchanged, so the PR re-arms without a review round (#2921, #2771).
- `cw dev-queue approve --override-must-fix` now also records an operator review approval bound to the overridden verdict's reviewed commit, so a large ticket shipped past a codex MUST_FIX park with `requeue --stage finalize` passes finalize's large-tier approval check instead of parking there (#2779, #2767).
- A large ticket parked at finalize's approval check on a lane with no review stage now has a release: `cw dev-queue show` lists an operator-only `approve`, which records an operator approval bound to the branch head as it stands, then `requeue --stage finalize`; previously both `approve` and the advertised `requeue --stage review` were refused. The release ships under `review.convergence: blocking` only (#2779, #2767).
- `cw dev-queue show` and refusal hints no longer list `requeue --stage finalize` for a MUST_FIX row in a lane whose pipeline has no finalize stage; they list a plain re-run of the stage instead, since `requeue --stage finalize` is refused there and only finalize honors a MUST_FIX override (#2765, #2760).
- **Orchestrator-relayed tracker comments are no longer read as operator-typed (#2617).** `/cw-orchestration` carries one *Posting tracker comments* rule, and the direct-post orchestration skills follow it (`cw post-comment` or the marker line). `is_agent_authored` and the auto-dev *Comment provenance rule* now also treat an unmarked comment that says in its own text it was authored or relayed by an orchestrator, agent or Claude as agent analysis (fail closed; the check never promotes a comment). `cw doctor` gives a `tool_denied` dead-session park a provenance-pointing recipe instead of the generic reap hint; the finding class and reap selection are unchanged. **Operator note:** no config key. A human who types one of the self-disclosure phrases in a ticket comment is read as agent analysis; restate the decision as a plain comment or via `cw dev-queue resolve`.
- **A kill or interrupt between a review recipe's decision and its dispatch no longer loses the job for the episode (#2507).** `address_review` and `auto_fix_ci` now commit their one-shot latch only after the post-lock dispatch outcome is decided (success, a launched worker, a recorded `pr.action_failed`, or the `auto_fix_ci` no-op), with a compare-and-set that skips a row whose episode ended or that another actor latched. A dispatch loop killed before the commit leaves the latch unstamped and the next tick re-fires the job; an `auto_fix_ci` live-session refusal (#2275) now never stamps instead of stamping and rolling back. A `KeyboardInterrupt` or `SystemExit` during a tick skips that tick's review dispatch (the post-lock stops, gh calls and repairs still drain), and one interrupted mid-dispatch logs `review_recipe_dispatch_interrupted` and leaves the remaining jobs armed. **Operator notes:** recovery is automatic, with no manual latch edit; expect one duplicate `pr.action_taken` per interruption. `review_recipe_repeat_fire_threshold` / `review_recipe_repeat_fire_window_minutes` now also bound dispatch for every client: at most `threshold` dispatches per window per ticket and recipe (default 5 per 20 minutes), counting retries, refusals and new episodes, so a retry can wait up to one window; a threshold of `0` or less disables both the page and the bound. A kill between the daemon spawn and the session save can still yield a second `/address-review` worker in the same worktree, as can a `--force`d second dispatch loop; see the runbook's "Review-recipe dispatch and the one-shot latch" section. `cw doctor`'s `review-recipe-liveness` check is only a coarse signal for a stuck job: it warns when no row in the job's client, lane and recipe group has fired, so one latched sibling row silences it.

### Changed

- **Review configuration is read from the default branch, not the reviewed branch (#3038, RFC 0017 I2).** `.claude/review-extras.md`, `.claude/review-policy.md` and `.claude/sensitive-files.yml` (and `.github/sensitive-files.yml`) are now read from `origin/<default-branch>`, or from the local `<default-branch>` when the tracking ref does not resolve (the chain the review diff uses), by the codex lane, the Claude confirm round and the codex fix loop's sensitive-file scope gate. They are instructed to be read the same way by the Claude-native `/auto-dev-review` and `/review` prose and by the opencode REVIEW prompts: the opencode lane is instruction-only, and its `review_config_modified:` friction entry is self-reported by the agent, not enforced by cw. Those lanes derive `<default-branch>` themselves (from `origin/HEAD`, else `main`), so for a repository whose default branch is not `main` and whose `origin/HEAD` is unset they can read a different ref than the codex lane. A branch that edits them is reviewed under the default-branch copy and the verdict says so; the edit takes effect only after it merges. When neither ref resolves, the files are treated as absent, the verdict says `REVIEW CONFIGURATION UNAVAILABLE`, and the fix loop parks an out-of-scope fix-cycle edit instead of skipping its sensitive-file check. A repo with none of the files on its default branch behaves as before. Operator note: the opencode REVIEW prompts now carry an instruction block, so a pinned copy of that prompt changes.
- Internal: the last two literal pipeline-terminal checks (`_clear_signoff_gate`, `_stage_advance_unchecked`) now use `stage_position(...).is_terminal`; no behavior change. Pin tests and a runbook note record that a large-tier `stage3_review` approval parks at REVIEW and that the finalize park stays at FINALIZE by design (#2762, #2760).
- Internal: `adopt_pr` and `pr_feedback` now share one PR identity and ref reader (`cw.pr_identity.read_pr_identity`); each caller keeps its own refusal order and message text, so no behavior change (#2985, #2944).
- Internal: split four oversized modules into packages; no behaviour change (#2999).

## [1.89.0] - 2026-11-06

### Fixed

- PR and review attention now treat a branch that is merely BEHIND as non-blocking while preserving CI failure, review-request, and DIRTY conflict handling (#2991, #2996).
- Red-shipped PR recovery now records when auto-merge must be re-armed, shows the marker in queue views, and pages once if the row is cancelled or parked for 30 minutes. (#2993)
- `cw status` and `cw dev-queue status` now explain why freshness auto-fast-forward failed, showing a stable reason and a redacted first Git error line. (#2978)

## [1.88.0] - 2026-11-06

### Added

- **`cw doctor` now reports `commit-hook/<client>` and `repo-bare/<client>`, and `cw dev-queue status` prints a `Commit hooks:` block (#2973).** `commit-hook` warns when a client's `.pre-commit-config.yaml` declares commit-stage hooks but `git commit` would run none: no executable `pre-commit` hook at the resolved hooks directory, a `core.hooksPath` that bypasses the install, a non-executable hook, or a hook whose recorded `INSTALL_PYTHON` no longer exists. `repo-bare` warns when `core.bare=true` is set on a checkout that has a working tree, which makes `git status` and the dispatch loop's auto fast-forward fail, and names `git config core.bare false`. Both are read-only advisory warnings; the status block is text-only (`--json` is unchanged) and bounded by a per-call timeout and a total time budget. `cw._git.git_hooks_dir` is the one hooks-directory resolver, shared with the codex fix-loop's `installed_hook`.
- **`cw worktree merge-probe [--worktree PATH] --base BRANCH` (#2979)** reports whether merging `origin/<BRANCH>` into HEAD would conflict: JSON (`base`, `base_sha`, `state`, `conflicted_files`, `detail`) and exit 0 (`up_to_date` / `clean`), 1 (`conflict`) or 3 (`unavailable`). Read-only, each git call bounded by 10 s, and it never fetches.
- `cw dev-queue adopted-prs -c <client>` lists PRs carried by live adopted rows as `<number> <branch>` lines. Finalize Step 4a's merge-gate sibling inventory now includes them, so an adopted PR on a non-prefix branch takes part in other tickets' overlap checks (#2949).
- **`cw review constrain <T> --file <path|-> [-c <client>]` records a binding operator constraint on the ticket's cw dev-queue row (#2964).** The new `TicketTask.operator_constraints` list (dev-queue schema v52) is read by the codex review prompt (also the Claude confirm round) as `## Binding Operator Constraints` and by the codex fix loop, which parks a cycle that introduces a mechanism a "do not add `x`" sentence forbids. Delivery is from the row on every tracker, independent of the provenance marker and operator login; the printed stdout block is only a human-readable mirror. The command is refused inside a headless worker, fails with no mirror when the row cannot be recorded, caps entries at 16 KiB (64 KiB per row) and records a `ticket.constraint_recorded` audit event. Constraints are append-only: retraction is tracked in #2968. Restart `cw dev-queue serve` after upgrading, because an older dispatch loop rewrites the queue without the list and erases recorded constraints.
- **A shipped PR that goes red after finalize now pages the operator, and `cw dev-queue recover-red-pr <T> -c <C>` recovers it (RFC 0016 B2, #2905).** Each enabled dispatch tick, after PR-state hydration, a read-only sweep (`cw.shipped_pr_signal`) looks at `COMPLETED` shipped rows whose OPEN PR hydrates `ci_ok` False; when a REQUIRED check is failing and auto-merge is armed it emits one `session.needs_attention` (`paused_status: shipped_pr_checks_failed`) per episode, and `cw queue peek` lists the row as `RED_SHIPPED_PR`. The command re-reads the live PR, synthesizes head-pinned CI-failure feedback with the shared `synthesize_pr_feedback`, disarms auto-merge (verified by read-back) and regresses the row to impl, so the fix passes REVIEW again before finalize re-arms auto-merge. Dev-queue schema v53 adds `TicketTask.shipped_red` and `red_pr_recovery_sha`; `OrchestratorConfig.shipped_red_signal_enabled` (default true; set false to turn the sweep and page off) is the global off-switch. New `gh.fetch_required_failing_checks` (`None` unknown, `[]` none failing). Follow-ups: #2989 (rewire the `auto_fix_ci` recipe), #2993 (persisted re-arm tracking). Closes #2905.

- **The plan's Adopted Assumptions, Non-Goals and Decisions now reach the review lane as decided constraints (#2984).** `cw dev-queue record-plan-decisions <T> -c <client> --plan .cw/plan.md` (run by the plan stage at Step 1g.1, idempotent, refused unless the row is at the plan stage) records them on `TicketTask.operator_constraints` under a new `OperatorConstraint.kind` label (default `operator`, no schema bump), with a 32 KiB plan sub-budget under the 64 KiB row cap and `ticket.constraint_recorded` now carrying `kind`. The plan prompt requires a `## Non-Goals` section. The codex review prompt renders them as `## Decided Scope`, the codex fix loop as a prompt-only block (they never feed the prohibition guard), and the Claude-native reviewers get a `## Decided Constraints` block from the new read-only `cw review decided <T> -c <client>`, which also prints `cw review constrain` entries. The `## Planned File Set` block no longer filters `## Decisions` down to file exclusions.
- **A finding that contests a decided constraint is held for the operator instead of being fixed or dropped (#2984).** Reviewers set the new `Finding.contests_decision` to a quote of the decision plus the concrete harm. A MUST_FIX contest is stamped `operator_actionable` and parks the run as `review_operator_actionable` (the whole verdict parks in the codex lane, before any fix cycle), with a comment opening `OPERATOR DECISION REQUIRED` and a `cw review settle` payload per finding; a SHOULD_FIX contest is a non-blocking note. No new blocker reason, disposition or event type.
### Changed

- **A clean merge of the default branch never causes a review; it is merged at most once, and only on a conflict (#2979, ADR-0022).** The clean-mode tip rule (`verify-tip`, `finalize`, `converge init` / `status`, the REVIEW staleness gate) now tolerates any merge of `origin/<default>` that `git merge-tree --write-tree` reproduces, whatever files it touches and on every loop backend; a conflict resolution or hand edit still gets a normal full review round (a resolution-only review is #2980), and `verify-tip`'s `detail` names the first offending commit and reason. The `CHANGELOG.md` / `merge_gate_ignore_paths` exemption and the claude-native allow-list are gone. Finalize Step 4c.5 takes no action on `MERGEABLE` + `BEHIND` (`behind_default_no_action`) and handles `CONFLICTING` with one merge and a plain push, never a rebase or force-push; `/prep-pr`, the pre-PR sync, Stage 2 and the review fallback merge only on a probe-reported conflict (each of those fences skips the probe when its fetch fails), the fix dispatch probes the same way and merges nothing (a conflict stops the dispatch), and `review-monitor` no longer rebases or force-pushes a `BEHIND` PR. The `branch_behind_main` REVIEW gate parks only on a probe-reported conflict, probed outside `dev_queue_lock` and failing open. `verify-tip` and `finalize` refresh `origin/<default>` once (bounded, 10 s, with an explicit refspec so a single-branch clone gets its tracking ref) when a clean-merge move reads stale for `non_merge_commit`, `second_parent_not_on_default` or `no_default_ref`, and the REVIEW gate's in-lock tip check git is bounded (10 s per call, a 30 s budget checked before each merge, so the worst case is the four git calls before the loop plus the budget plus one merge, stale on timeout).
- **`cw.gh` split into a package (#2836).** `src/cw/gh.py` (1398 lines) is now `src/cw/gh/` with one submodule per concern (`runner`, `probes`, `issues`, `pr_reads`, `merged`, `branches`, `pr_writes`, `filing`). `cw.gh.<name>` imports and `cw.gh._sp.run` patches are unchanged; code moved verbatim. The architecture test's direct-`gh` allowlist is now the `cw/gh/` package prefix.
- **A non-green adopted PR now enters at impl with synthesized repair feedback instead of parking `adopt_pr_not_green` (RFC 0016 B1, #2944).** `cw dev-queue add <T> --adopt-pr <N>` builds a bounded `ReviewFeedback` from the live PR with the new shared `cw.pr_feedback.synthesize_pr_feedback`: conflicted files from a real `git merge-tree`, and each failing Actions job's `--log-failed` tail (terminal-stripped, redacted, 6 KiB per check, five checks). All PR, CI and path text is quoted between SHA-tagged untrusted-data markers. `--adopt-pr --stage impl --review-feedback-file` now supplies the feedback instead (it must match the PR's repo, number and head); `--stage review` refuses a non-green PR. Stage 2 skips `plan_missing` and gate 2's scope script for such a no-plan repair row (keyed on `review_feedback` and the adoption `branch`). A requeue of a park that is now non-green refuses and names `remove` + re-`add`. `adopt_pr_not_green` is no longer stamped; `cw.dev_queue.ADOPT_PR_NOT_GREEN_DISPOSITION` becomes the read-only `LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION` (still released by requeue, still reap-gated) and the `adopt_pr_not_green_at_intake` blocked reason is removed.
- **The pre-commit mypy hook's `additional_dependencies` are now exact `==` pins matching `uv.lock`, and a new `hook-pins` hook (`.claude/scripts/check_hook_pins.py`) fails on drift or any non-exact pin (#2961).** Floor-only specs let the hook's isolated env resolve a newer `click` than the lock; after a lock upgrade the check prints the replacement lines. Transitive dependencies of the nine packages still float.
- **The disarm-with-read-back primitive moved from the repair recipe engine to `cw.pr_unarm.ensure_pr_unarmed` (#2945).** `repair_engine` now calls the shared function (timeouts unchanged); `cw queue peek`'s `_PEEK_STATUSES` constant is replaced by the `is_peek_row` predicate, and `echo_requeue_outcome` gained keyword-only `reason` and `extra_payload` (defaults leave every existing payload unchanged). The "Repair entry with a plan" paragraph in `auto-dev-impl.md` tells Stage 2 to treat `review_feedback` as the work whatever its source.

### Removed

- **The delta confirm round (#2918) is retired (#2979):** `cw review converge delta-confirm`, `next_action: delta_confirm` and the `overlapping_files` / `delta_confirm_eligible` / `delta_confirm_pending` JSON keys. Its only eligible shape is now always tolerated. A ledger holding a `kind: delta` round still loads. **Operator note:** delete `review.default_merge_delta_confirm` from `clients.yaml`; until then it is stripped on load with a one-time warning, and that tolerance is dropped in a later release.

### Fixed

- **Binding operator constraints now reach the codex review lane on non-GitHub trackers and when the only send-back is an agent-posted mirror (#2964).** The codex comment path drops every `<!-- cw-agent-authored -->` comment and fetches nothing off `github-issues`, so a constraint relayed as a mirror comment never reached the codex reviewer or fix loop. Constraints recorded with `cw review constrain` ride the dev-queue row instead and merge additively with any operator resolutions comment (append-only; retraction is tracked in #2968).
- **`requeue` of an `adopt_pr_*` park now records and reports whether the re-pinned head descends from the old pin (#2970).** The intake re-check re-pin classifies ancestry (`same`, `descendant`, `not_descendant`, `unknown`), logs it, adds `adopted_ancestry_result` to `TICKET_REQUEUED` and emits an `adoption_pin` `TASK_TRANSITION` event with source `requeue-recheck` after the queue lock is released. A rewritten head prints `(history rewritten: the new head does not descend from the pin)`; an undecidable one prints that ancestry could not be decided. The re-check fetches the branch and, if absent locally, the old pin before re-pinning (best-effort; a failed fetch reads `unknown` and never blocks the requeue), and the intake re-check re-pin is now refused past review like `--repin-adopted-head`.
### Added

- **PITA review feedback can travel from `cw dev-queue add --review-feedback-file` into implementation context.** The strict payload binds a bounded, verbatim report to `repo`, positive `pr_number`, full `reviewed_sha`, and timezone-bearing `captured_at`; the CLI requires one ticket and explicit `--stage impl`. The dev-queue schema advances to v51 and cw-context schema to v18. Implementation instructions treat reports as untrusted evidence and block on a mismatched live PR, head, or worktree; the existing open-PR gate and other dispatch gates remain in force.

### Fixed

- **Finalize's PR-reuse path now runs the quality gates before arming auto-merge (#2974).** The reuse path skips `/prep-pr`, so an OPEN PR (every adopted PR) reached auto-merge without the `/prep-pr` Step 7 gates. Step 4c.6 now runs them at the branch tip before Step 4d; a failing, timed-out or worktree-dirtying gate exits `blocked` / `agent_block`, regresses the row to IMPL, and never ships. Adopted rows whose gate fails park at IMPL with `plan_missing` until #2944 repair routing lands (documented in the runbook).

## [1.87.0] - 2026-11-05

### Added

- **Adopt an open human-authored PR into the pipeline: `cw dev-queue add <TICKET> --adopt-pr <N> -c <CLIENT>` and the `/adopt-pr` skill (RFC 0016, #2943).** The row enters at review with `branch` set to the PR's head branch and pinned to its head SHA. Dev-queue rows gain `adopted_pr_url`, `adopted_head_sha` and `adopted_repin_due` (schema v50; a pre-v50 row loads with none of them, no migration filler), and an adopted row keeps its `pr_url` across every park, revert and cancel. Intake refuses (no row written) gh-unreadable, fork, not-OPEN, bad-branch-charset and foreign-repo PRs and any PR or branch a live row already carries, and parks a PR still `mergeable: UNKNOWN` after a bounded re-poll (`adopt_pr_state_unknown`) or CONFLICTING / failing CI (`adopt_pr_not_green`); a plain `requeue` re-reads the PR and releases the park only once it is green. A head that moves outside a cw session parks the row `adopted_head_drift` before the next claim; `cw dev-queue requeue <T> -c <C> --repin-adopted-head` re-pins only to a descendant head. The pin advances automatically only at the lock-free session-end settle (descendant heads only) and after the repair recipe's lease push. The open-PR gate treats an adopted row's own PR as not stale. `prep_pr_finalize.py ready` flips an adopted draft PR to ready immediately before finalize arms auto-merge, and review runs with no `.cw/plan.md` for an adopted row. `pr_hydrate.summarize_status_checks` and `repo_slug_mismatch` are now public (no alias for the old underscore names).

- **`cw orchestrate status` output is now bounded, and `--since` reads only new events (#2937).** `--limit N` caps `recent_events` (default 20, unchanged; `0` returns none). `monitored_prs` is now capped at 50 by default, PRs with unresolved threads listed first (ties keep file order); `--pr-limit N` (at least 1) sets the cap and `--all-prs` removes it, and the two together are a usage error. `--since EVENT_ID` reads only the events after that id: the inbox is scanned backward from the end in 64 KiB blocks, so the cost scales with the events after the id instead of with total history, and an id no longer in the log replays from the start with the existing `cursor ... not found` warning. Under `--since`, `last_stage`, `last_tick_by_client` and `attention_events` reflect only that window; without it they are unchanged. `--since` is for one-shot incremental snapshots: a long-lived or polling consumer should use the follower (`cw event tail --follow`, or `cw orchestrate watch` for the attention stream) instead of repeated `status` calls. `--json` adds `recent_events_total` (events read before `--limit`: the whole inbox, or the post-cursor window under `--since`), `monitored_prs_total` (before the cap) and `events_since` (the `--since` id, else `null`); every existing key is unchanged. The human output reads `Monitored PRs:     50 of 60 (use --all-prs for all)` and `Recent events:     20 of 25` when a list is truncated, and is byte-identical otherwise. The same backward scan now positions `InboxFollower`, `cw event tail --follow` and the follower's post-prune re-resolve when they start from a cursor, so their startup no longer reads the whole inbox; `read_events(since_cursor=...)` is unchanged.

### Changed

- **`cw` loads only the command it runs (#2934).** The root group now imports a top-level command's module on first use, from a static name map in `cw.cli._lazy`, instead of importing every command module on every invocation. `cw --version` and `cw --help` drop from about 0.37s to about 0.045s, and top-level shell completion imports no command module. `--help` output is unchanged. `cw.cli` now exports only `main`; the private helpers it used to re-export (`_spawn_*_impl`, `_WAIT_EXIT_*`, the sentinel helpers and others) are imported from their defining modules, and `_emit_freshness_subline` moves from `cw.cli._base` to `cw.cli._freshness`. A new top-level command must be added to `LAZY_COMMANDS`; `tests/test_cli_lazy.py` fails on drift. Each command still pays its own module's import cost (e.g. the `agent-spawn-pre` hook).

- **`cw list` and `cw status` no longer run `reconcile()`; they are pure reads (#2938).** Both used to run a full reconcile, which took `sessions_lock`, ran `gh`/`git` pre-passes and `claude agents --json`, and could reap or propose reaping phantom sessions, park rows, dispatch fix workers and request reviewers. They now read `sessions.json` (and, for `cw status`, the event inbox) only. A dead session keeps showing as recorded until the next dispatch tick, `cw start` or `cw doctor --reap`. They no longer print `Reaped phantom session: ...`, and `CW_SESSIONS_LOCK_TIMEOUT_S` no longer affects them. `reconcile()` no longer accepts `lock_timeout_s`, and `cw.cli.sessions._check_and_mark_dead_sessions` and `cw._flock.operator_read_lock_wait_seconds` are removed. The pure-read commands safe for pollers, and their first-touch caveats, are listed in `cw guide`.
- **A ticket's git branch is now resolved at one seam, ready for a row that records its own branch (#2948).** Dev-queue rows gain a nullable `branch` (schema v49; a pre-v49 row loads with it unset, no migration filler), validated as `^[a-zA-Z0-9][a-zA-Z0-9/_.-]*$` with no `..`. Every place cw derived `<feature_branch_prefix>/<ticket_id>` itself (worktree provisioning and reuse, the occupancy screen, the open-PR and tracker-MCP gates, the merged-PR fallbacks, the codex boot baseline, the fix-dispatch and conflict-repair jobs, unowned-RUNNING adoption, review history and the doctor wedge check) now calls `cw.models.resolve_feature_branch(ticket_id, client, task)`, which returns the row's `branch` when set and the prefix/ticket name otherwise. Nothing writes `branch` yet, so every existing row resolves exactly as before. `cw-context.json` moves to schema v17 and carries the row's branch as `queue_metadata.branch` (null for a normal row); every auto-dev stage doc that uses `<branch-name>` now defines it from that key, falling back to `<branch-prefix>/<ticket-id>`, and finalize Step 4a's own-ticket self-exclusion reads it. `cw.reconcile.feature_branch_key` is removed with no alias; import `resolve_feature_branch` from `cw.models` instead.
- **The default `cw orchestrate status --json` `monitored_prs` list is now capped at 50 (#2937).** A consumer that relied on receiving every monitored PR must pass `--all-prs` (or a larger `--pr-limit N`); `monitored_prs_total` reports the pre-cap count. Separately, a follow cursor that sits on an unknown-event-type line (a type this build does not know, skipped by the parser) is now located by the backward scan, so `InboxFollower` and `cw event tail --follow` resume after it, where they previously replayed from the start with a `cursor ... not found` warning. `read_events(since_cursor=...)` is unchanged and still replays in that case.
- **`cw queue peek` now parses `sessions.json` once per run instead of two to three times per RUNNING ticket (#2935).** `build_peek_rows` reads the file a single time for the RUNNING tasks' session ids and hands the lookup to `find_transcript_for_ticket` and `_compute_jsonl_idle_min` through a new optional keyword-only `refs_index` parameter; without it each still reads the file for its own ticket. Output, including `--json`, is unchanged, and a missing or corrupt file still yields blind rows. With no RUNNING session ids the file is not read. The snapshot is taken at the start of the pass, so a session row changed while peek is running is no longer seen mid-pass.

- **`cw dev-queue status` parses `clients.yaml` once per run, and `load_clients()` uses libyaml when present (#2936).** Status used to re-parse the file once per client in the effective-config table and once per client in the tick section, so a run over N clients parsed it up to 2N+1 times; it now loads it once and shares the result with the paused-lane views. `load_clients()` parses with libyaml's C loader (`yaml.CSafeLoader`) when PyYAML was built with it, and re-parses with the pure-Python loader if the C loader raises, so a malformed file reports the same error text as before. `load_effective_clients()` takes an optional `clients` mapping to merge pause overrides onto instead of loading the file itself. Status output is unchanged. One extra parse remains for a client whose last tick is a `freshness_gate` skip with a `non_main_head` or `main_detached` detail (the freshness subline resolves its own client).

## [1.86.0] - 2026-11-04

### Added

- **Delta confirm round for a default-branch merge that overlaps the branch's files (#2918).** `verify-tip` and `finalize` now name the branch files a merge of `origin/<default>` overlaps when that overlap is the only reason the tip was rejected: the JSON adds `overlapping_files` and a `detail` reading `verify-tip: merge of origin/<default> overlaps branch files: ...`, for any clean-mode ledger while `review.default_merge_tolerance` is on, so a park says which files and which check decided. A client that sets the new `review.default_merge_delta_confirm: true` (default off) can record such a merge without a full re-review: the new `cw review converge delta-confirm` runs the ledger's independent confirm backend over only what the merge brought into the overlapping files, with the branch's own hunks as context, and cw writes a `kind=delta` round itself (`record-round` refuses `kind: delta`). A clean delta round moves `last_clean_sha` to HEAD; findings reopen the loop and charge a fix cycle. It is refused, writing nothing, unless the live client config has the flag, the loop is claude-native with an independent confirm, and every merge since the clean sha is a textually clean two-parent merge. `verify-tip` adds `delta_confirm_eligible: true`, finalize Step 4.0b runs the round before parking, `converge init` / `status` keep the ledger converged with `delta_confirm_pending: true` and `next_action: delta_confirm`, and `cw review history` shows the round as `kind: delta`. The command fetches nothing, a fetch failure never reaches it, and exits 3 and 4 follow `cw review confirm`. The Step 4.0 approval fence is unchanged and still never checks file overlap.
- **`cw doctor --reap --ticket <T> -c <C>` repairs one ticket and nothing else (#2716).** The scoped reap reverts RUNNING rows, collapses BLOCKED_ON_USER rows, cancels terminal_sibling parks and reaps phantom or daemon-stale sessions only for the named (client, ticket); a session is reaped only when its own session record names that client and ticket, and one whose record is unreadable or belongs to another client is skipped and reported as the warn-level `scoped-reap/session-skipped` check. It skips the global `reconcile()`, the leaked-worker sweep, the routed-result close and audit-outbox retry, and the read-only preflight battery, and its report names each check it ran and skipped as `scoped-reap/*` entries in `checks` (scoped findings only in `wedge_findings`), led by a `scoped-reap/scope` check that echoes the resolved `client/ticket` and the matched-finding count (warn-level when nothing matched, so a mistyped `-c` or `--ticket` is visible; the exit code is unchanged). `--ticket` requires `--reap` and `--client`, and cannot be combined with a SESSION argument or `--routed-session-id`; `--client` requires `--ticket`. The unscoped `cw doctor --reap` is unchanged, including its pre-existing ticket-id match across clients (#2928).
- **Declared-path conflict repair recipe (#2917, follow-up to #2914).** A client can now opt into the `repair_mechanical_conflict` review recipe with a `mechanical_conflict_repair` entry in `clients.yaml` (`paths` globs, `repair_command` and `verify_command` argv lists, `repair_timeout_seconds` / `verify_timeout_seconds`, each 1-600). When a shipped (`COMPLETED`) row's PR is `CONFLICTING`/`DIRTY` and every conflicted path matches a declared glob, the recipe merges `origin/<default>` into the branch in a detached scratch tree, runs the repair command mid-merge, stages only in-scope paths, refuses leftover conflict markers, commits the merge, verifies that nothing outside the globs changed, runs the verify command, force-pushes with a lease, and re-arms auto-merge only behind the existing review-approval and tip fence (clean mode ends unarmed with `paused_status: mechanical_repair_unarmed`). Any conflict outside the globs, CHANGELOG.md included, parks `out_of_scope_conflict` and touches nothing. Presence of the entry is the opt-in (behind `review_recipes_enabled`); a lane or ticket `review_recipes: {repair_mechanical_conflict: false}` vetoes it. New `pr.action_failed` dispositions: `out_of_scope_conflict`, `merge_failed`, `repair_failed`, `repair_incomplete`, `repair_out_of_scope`, `check_failed`; the `evidence_snapshot` adds `conflicted_paths`. A silent duplicate head (no textual conflict) is not detected. Without the entry, behavior is unchanged.
- **`cw doctor` now names an operator-gated park that holds a lane slot (#2739).** The new advisory `wedge/operator-gated-park` (class 13) reports a `BLOCKED_ON_USER` row that occupies a lane slot while parked on `finalize_gate_held`, `stale_dispatch_gate`, `attempt_cap_blocked` or a `codex_fix_*` blocked reason. Class 5 skips these rows because they only look dead, so before this a slot held by one was named by no finding. The advisory selects rows with the same `_is_operator_gated_park` predicate as the class-5 exclusion, so the two cannot disagree. Its recipe is the row's own first `cw dev-queue` next command (a human-kept gate's is labelled operator-only), never `cw doctor --reap`. `--reap` leaves the queue row unchanged through any reap selector (a session bound to the row is reaped only on its own class 6/8 evidence), and `cw doctor`'s exit code and JSON shape are unchanged.
- **`cw doctor` and `cw dev-queue resolve`/`approve` now flag a dispatch loop older than the checkout (#2729, follow-up to #2702).** `cw dev-queue serve` records its package version and the commit of the checkout it imported, with its pid and start time, in the singleton lock file at start. The new `dispatch-loop-code` doctor check reports `[WARN]` (exit code unchanged) when the live loop's commit differs from the checkout's HEAD, naming both identities and the `cw dev-queue serve` restart; a loop that started before this release, or whose commit git could not read on exactly one side, is reported as identity unknown, not as stale, and no recorded lock holder reads as `no dispatch loop lock holder recorded`. The check compares the checkout HEAD only, does not see a `serve --force` loop (it records nothing), and silence is not proof the loop is current. `resolve` and `approve` print the same text as a `warning:` (or `note:` for an unknown identity) line on stderr before they write, and never block the write. The loop is not made to exit or reload on a checkout change.

### Changed

- **The CHANGELOG conflict-repair recipe's generic steps move to a shared engine (#2917).** `cw.reconcile.review_recipes.repair_engine` now holds the act phase, latch, prepare, disarm, lease push, fence, arm and park logic behind a `RepairSpec` strategy descriptor, and `changelog_repair.py` keeps only its detect and its three CHANGELOG strategy steps. `changelog_repair_git.py` is renamed `repair_git.py`, `changelog_repair_fence.py` is renamed `repair_fence.py`, and `cw.changelog_rebuild.ChangelogRepairDisposition` moves to `cw.repair_disposition.RepairDisposition` (value strings unchanged). `_dispatch_changelog_repair` / `_RepairJob` become `repair_engine.dispatch_repair` / `RepairJob`, so patch targets move with them. The CHANGELOG recipe's events, `changelog_repair_*` log lines, `changelog_repair:<client>:<ticket>` post-lock label, commit identity and disposition value strings are unchanged. Three hardening changes in the shared git helpers also reach it: the lease push now pushes the verified sha (`<new_sha>:refs/heads/<branch>`) instead of `HEAD:refs/heads/<branch>`; `git merge-tree` and `git diff --diff-filter=U` output is parsed NUL-separated (`-z`), so a conflicted path containing whitespace stays intact; and a failed `git diff --diff-filter=U` now stops the repair with the calling step's disposition instead of reading as "no unmerged paths".
- **A converged clean-mode ledger now stays converged across a tolerated default-branch merge (#2861).** `cw review converge init` and `converge status` share `verify-tip`'s #2815 predicate, which moved from `cw.cli.review.converge_tip` into `cw.review_convergence`: a converged claude-native ledger whose HEAD moved past `last_clean_sha` by merges of `origin/<default>` that touch no branch file is kept (`init` reports `default_merge_tolerated: true`, `status` reports `next_action: done` with the same key), where `init` previously reopened it for another loop round plus a confirm round (#2821). The REVIEW staleness gate no longer parks `review_artifacts_stale` for such a ticket: when `review.reviewed_sha` is behind HEAD it derives the tolerance itself from the worktree ledger, the worktree's git state and the live client config, never from the sentinel, and fails closed on anything unreadable. On `init`, `status` and the gate, the codex lane (only a claude-native ledger is tolerated), blocking mode and `review.default_merge_tolerance: false` stay strict; `verify-tip` and `finalize` keep their #2815 behavior. No reason token or sentinel field changed, and the gate adds no log or audit line.
- **`cw doctor --reap --routed-session-id` now closes a named routed-result session immediately (#2708).** A session named with `--routed-session-id` no longer waits for its transcript to reach the 30-minute staleness bucket: it goes through the same close as `cw dev-queue approve` and `requeue`, which stops the worker and confirms it gone from the daemon roster before the status flips. Only the named close stamps `reap_reason=routed_result_stranded` on the session; approve and requeue leave `reap_reason` as it was. The liveness evidence the close relies on is printed to stderr before the stop. The named close writes its durable audit intent before it stops the worker, so an unwritable audit outbox refuses the close with nothing stopped; a stop that does not complete (refused, or aborted by an unexpected error or interrupt) withdraws the intent it just wrote, so an unfinished close leaves no stranded audit record (an intent kept from an earlier attempt whose stop succeeded is left for the flip-only retry). A failed or unconfirmed stop, and every other refusal (unknown id, not a routed-result session, pinned by an occupied row, background work draining, an unreadable or restart-shaped roster), names the session and the reason on stderr and exits 1; nothing is flipped. The command does not check non-subagent background work or transcript age. `--json` without `--yes` returns `confirmation_required: true` with the requested ids under `routed_result_session_ids`; the report schema is otherwise unchanged. The close audit event shared by `cw dev-queue approve`, `requeue` and the named close (`SESSION_REAP_AUTHORIZED`) now carries the session's own lane instead of always `default`; this differs only for sessions with a stamped non-default lane. The unnamed `--reap` sweep, the reconcile page and the positional `cw doctor --reap <selector>` form are unchanged.
- **A missing `claude` binary no longer charges the unproductive-attempt ceiling (#2722, follow-up to #2695).** `RealNativeDaemonClient.spawn_bg` now raises the new `ClaudeBinaryNotFoundError` (a plain `CwError` subclass, same message) when the `claude` executable is missing, and `_INFRA_SPAWN_ERRORS` includes it, so the failure reverts the row without moving it toward `attempt_cap_blocked`. A `FileNotFoundError` for the spawn working directory (a vanished worktree) stays a plain `CwError` and still charges. Every other plain `CwError` wrap from `claude --bg` (a non-zero exit, including SSH or credential walls and CLI flag breaks, and an unparseable session id) still charges. The spawn-error backoff, `spawn_error_count` and the lane circuit breaker are unchanged.

- **A `stale_dispatch_gate` park now records the open PR it found (#2740).** The pre-dispatch open-PR gate asks `gh pr list` for `number,url` and stamps the first open PR's URL onto the parked row's `pr_url` when the row has none, so `cw dev-queue show` prints `pr: #N <url>` instead of `pr: -`. A lookup without a usable `url` still parks with `pr_url` null; a failed lookup still never gates and is never cached (#1862). `requeue` clears `pr_url`, and the next claim re-runs the gate, which reads the 300s `open_pr_probe` cache that `requeue` does not invalidate: within 300s of the earlier probe the row can re-park on the earlier PR (and its URL); after that window a later PR is recorded fresh. The row is still not auto-released on merge (#1902); with a `pr_url` it is now hydrated by `pr_hydrate` and can emit `pr.*` events, and opt-in review recipes can see it. `cw.gh.pr_exists_for_branch` now returns an `OpenPrLookup` named tuple (`open_pr`, `gh_available`, `url`) instead of a 2-tuple, `resolve_stale_pr_ticket_ids` returns a ticket-id → URL mapping, and the `open_pr_probe` cache entries in `dispatch_state.json` gain an optional `pr_url` (an older entry loads with it null). The `cw dev-queue tasks` PR column now renders `#N` rather than the first 10 characters of the URL (always `https://gi`); an unparseable value is still shown truncated.
- **The post-lock reconcile drain now runs at most `MAX_STOP_JOBS_PER_TICK` (5) daemon stop jobs per tick (#2551, follow-up to #1232).** The drain is serial and each stop is bounded at ~10 s, so a tick that queued many stops held the caller for N x 10 s. Each `PostLockJob` now carries a `StopKind`: a surplus `RECOVERABLE` stop (every completion-path stop except the shipped-release stop, plus the leaked-worker sweep's stop) is dropped with a `post_lock_stop_cap_dropped count=N cap=M labels=...` warning because the next tick's leaked-worker sweep re-finds the roster worker; the surplus shipped-release stop is `CARRIED` to the next drain, where it runs first and counts against that tick's cap. Non-stop jobs (gh calls, review dispatch) are never capped, counted toward the cap or dropped, and keep their relative order, and a raising stop still counts against the cap and is isolated as before. The carry-over is in-process only: if the process exits first, the surface is still stopped by the next sweep and the close audit stays `pending_stop` until the doctor retry finalizes it. `is_surface_stop_queued` also sees carried stops, so the sweep does not double-queue them.

- **The `cw-session-watch` arm-automerge recovery fence no longer uses command substitution or `--jq` (#2753).** It now prints the head SHA with `git rev-parse HEAD`, has the operator substitute the printed 40-hex value into `arm-automerge --head-sha`, and decides whether to remove the queue entry with `gh pr view --json state | grep -Eq`. The exit-code arms (0/1/3/other), the NOT-arming default-deny and the `--match-head-commit` pin are unchanged; an unsubstituted placeholder is rejected by `arm-automerge` with exit 2 and arms nothing. The doc lint's exemption map is now empty.

- **`cw queue peek` now takes the last real result block inside one assistant text block (#2577, follow-up to #2515).** `_scan_assistant_content` extracted a block, then handed the whole text to `parse_stdout`, so a text block quoting two result blocks collapsed to `multiple_result_blocks` and was skipped, leaving the row's sentinel status stale. It now runs `parse_last_block` on each text block: the last real block wins, and a placeholder or the documented example beside it no longer hides it. Unchanged: a text block whose last real block is unusable still does not replace an earlier valid sentinel (peek ignores `BlockedResult`), usage-limit detection is still independent of sentinel framing, and queue_peek's ticket-identity handling, `tool_result` scanning and recommendation logic are untouched (#1678).

- **`cw.codex_fix_loop._driver` is split; the review-pass code moves to a new `review_pass` module (#2888).** Cycle 0's `run_review` wrapper, the per-cycle `_rereview` and the prompt-size handling (`_log_input_too_large`, `_input_too_large_block`, `_budget_seconds`) now live in `cw.codex_fix_loop.review_pass`, taking `_driver.py` from 959 to 728 lines. The functions are moved verbatim and `_driver` re-imports `_rereview` and `_review_cycle_zero`, so `run_review_with_fix_loop`, the package re-exports and every `_driver._rereview` patch target are unchanged. No behavior change; the only observable difference is that the two moved log lines now come from the `cw.codex_fix_loop.review_pass` logger.

- **`cw.reconcile.concierge` is now a package (#2895).** The 1026-line `concierge.py` is split into one submodule per concern: `_common` (recipe keys, `DEFAULT_CONCIERGE_RECOVERIES`, `resolve_concierge_recipe_enabled`, `ConciergeCandidate` and the helpers recipes 1 and 2 share), `false_park` (recipe 1), `park_marker_poison` (recipe 2), `cancelled_row` (recipe 3) and `core` (`run_concierge_recoveries`). The code is moved verbatim and `cw.reconcile.concierge` re-exports its public names plus the private ones tests import, with a pinned `__all__`, so every `from cw.reconcile.concierge import ...` still resolves. Patch targets move to the submodule that reads the name (for example `cw.reconcile.concierge.park_marker_poison.salvage_terminal_result`, `cw.reconcile.concierge.core._detect_cancelled_row_candidates`). No behavior change; the only observable difference is that recipe 2's two door-refusal warnings now come from the `cw.reconcile.concierge.park_marker_poison` logger (a child of the old `cw.reconcile.concierge` logger).

- **`cw.reconcile.core` is split (#2896).** The 1056-line `core.py` keeps `reconcile()`, `_reconcile_locked`, `_drain_deferred_jobs`, the single `sessions_lock` acquisition, the daemon roster query and outage guard, and the phantom tail. Two new sibling modules take the rest, moved verbatim: `cw.reconcile.prepasses` holds the lockless pre-lock captures (`_capture_codex_clean_probes`, `_capture_plan_probes`, `_capture_dirty_checks`, `_capture_harvest_facts`, `_capture_closing_prepasses`, and the gh merge-state loop, now `_capture_merge_state`), and `cw.reconcile.locked_sweeps` holds the in-lock sweep wiring (`_run_terminal_backstops_and_sweeps`, `_without_acts_in_flight`, `_verify_supervisor_session_id`, plus the new straight-line groups `_run_pre_guard_sweeps` and `_run_post_guard_sweeps`, called from `_reconcile_locked` in the same order as before). `_capture_dirty_checks` now takes the roster reader as `roster=`, and `reconcile()` passes `cw.reconcile.core._claude_agents_json`, so that stays the one patch seam. `from cw.reconcile import reconcile, _reconcile_locked, _verify_supervisor_session_id` still resolves. Patch targets move to the module that reads the name (for example `cw.reconcile.prepasses.load_dev_queue`, `cw.reconcile.locked_sweeps.run_escalation_sweep`); a stale `cw.reconcile.core.<name>` patch for a name core no longer imports raises. The lock order (ADR-0019) is unchanged and there is no behavior change; the only observable difference is that the pre-pass read-error warnings now log under `cw.reconcile.prepasses` and the `csid_mismatch` warning under `cw.reconcile.locked_sweeps` (both siblings of the old `cw.reconcile.core` logger).

- **The main-checkout drift checks and concierge recipe 3's `git log` no longer run under `sessions_lock` (#2546, follow-up to #1232).** `reconcile()` now captures both before taking the lock, after the shipped-release pass and before the harvest pass (`cw.reconcile.lockless_prepass`), each within its own 20 s budget (checked between items, and started when that probe set's own capture starts, so a slow drift pass cannot spend recipe 3's budget), and the in-lock sweeps only read the results. The fail-safe posture is unchanged: a git error is still stored as no drift (the client's latch resets as before) and as "no commits ahead" (the CANCELLED row is not restored). A client or row with no usable result (not captured, budget spent, or older than 180 s, or a row whose worktree path changed since capture) defers to the next tick: main drift emits nothing and leaves its latch alone, with a `main_drift_probe_unavailable` warning logged once per affected client (logger `cw.reconcile.main_drift`), and recipe 3 restores nothing, with a `cancelled_row_probe_unavailable` warning logged once per affected row (logger `cw.reconcile.cancelled_row_probes`). Recipe 3's capture runs only when the concierge and its `cancelled_row_restore` recipe are both enabled. A state or dev-queue read error in the pre-pass defers both sweeps for that tick: one warning, no events, no latch changes, no restores. `cw.reconcile.main_drift` leaves the lock-invariant allowlist.

- **The salvaged-sentinel scope check no longer runs git under `sessions_lock` (#2641, follow-up to #1487).** A salvaged `AUTO_DEV_RESULT` still has its self-reported `scope.files` / `scope.lines_actual` corrected against the branch's real diff, but `reconcile()` now takes that `git merge-base` / `git diff --numstat` measurement before the lock, after the main-drift / recipe-3 pass and before the harvest pass (`cw.reconcile.lockless_prepass.capture_salvage_scope_probes`, 20 s budget, checked between sessions), for every live DAEMON session with a worktree whose transcript carries a post-impl sentinel. The in-lock phantom, idle and concierge sentinel parses only look the measurement up and apply it. The fail-safe posture is unchanged: an unresolvable client still measures against `main`, and a git failure still leaves the self-report uncorrected with a `scope_verification_unavailable` warning. A session with no usable measurement (not captured, budget spent, older than 180 s, or a sentinel that changed since capture) is still salvaged, with its scope as reported and one `salvaged_scope_probe_unavailable` warning (logger `cw.reconcile._shared`). A state read error in the pre-pass leaves every scope uncorrected for that tick, with one warning. `cw.reconcile._shared._sentinels` leaves the lock-invariant allowlist, which is now empty.

- **The strict and lenient checked-out-branch probes are now one (#2903, follow-up to #2662).** `cw.worktree.probe_checked_out_branch` runs the single `git branch --show-current` call (`GIT_*` stripped, `LC_ALL=C`, UTF-8 with `errors="replace"`) and returns a `BranchProbe`: `OnBranch(name)`, `DetachedHead()`, `NotARepository()` (stderr carries an allowlisted per-row phrase) or `ProbeUnavailable(error)` (a `BranchLookupError` for any other non-zero exit, or the `OSError` that stopped git). It never raises. The reconcile dirty check reads it through the seam `cw.reconcile._deps.probe_checked_out_branch` (was `cw.reconcile._deps.checked_out_branch`); `BranchLookupError` and the stderr allowlist move to `cw.worktree._git`. The worktree dirty check's park reasons, deferral kinds and `WorktreeProbeError` details are unchanged. The lenient `_checked_out_branch` keeps its name and `str | None` contract as a thin wrapper; its one observable change is decoding: a branch name that is not valid UTF-8 now reads as a replacement-decoded name instead of raising `UnicodeDecodeError`.

### Fixed

- **A hung `git fetch` no longer stalls the dispatch tick, and a refused `verify-tip` fetch is no longer reported as a stale tip (#2910).** Every read-only fetch the tick runs (the freshness gate's, the claim path's through `create_worktree`, and the fix agent's) now goes through one fetch gate, `cw.worktree.TickFetchGate` (15 s per call, 30 s per tick, a 120 s per-client backoff after a timeout, and the loop's existing once-per-distinct-failure warning dedup); an expiry or a gate skip reads as freshness unknown, so the client still dispatches with no `ticket.needs_sync`, no freshness-block latch change and no override-file write, and the tick's auto fast-forward is now a local, untimed `merge --ff-only origin/<default>` (`refresh-all`'s `pull --ff-only` and the claim path's `submodule update` stay unbounded, and `_run_git` refuses a timeout on any verb but `fetch` and `ls-remote`). `cw review converge verify-tip` / `finalize` report a fetch that cannot run or is refused as the new `TipReason` `tip_check_fetch_failed` (still `rereview_required`, exit 1, no demote; a branch origin does not have stays `head_not_origin_tip`), the changelog-repair fence does the same for an unreadable origin tip, and the finalize stale-tip park for that reason lists a plain `requeue --stage finalize` (sentinel `next_actions: ["requeue_stage_finalize"]`), never `--stage review`; the `review_tip_check: stale` token is unchanged.
- **Plan scope conformance no longer reads bare filenames nested under a directory bullet as scope drift (#2909).** A `## Files Modified` list written as `- some/dir/` with nested `  - tool_a.py` bullets was reported as unplanned drift because the parser took each bare token as a root-level path. Both parsers (`check_plan_scope_conformance.py` and `cw.plan_files.parse_plan_files_modified`) now resolve a bullet indented deeper than the most recent directory bullet, whose token has no `/`, to `<dir>/<token>`; a bullet at the same or lesser indent resets the context, and so does a table row. A nested token with its own `/`, and a bare filename with no directory, are unchanged. The gate script is now `cw-script-version: 3`, so `auto-dev-impl.md` Step 2.5 gate 2 requires v3 and a stale linked v2 copy will HEADLESS BLOCK until `scripts/install-skills.sh` is re-run. `cw dev-queue approve --scope-drift` grants stay bound to the head (#2337); there is no basename matching against the diff.
- **The reconcile dirty-check helper no longer reads its own errors as clean (#2662).** A missing worktree directory still reads clean. A detached-HEAD or non-git worktree directory, or a session whose client was removed from a non-empty `clients.yaml`, now parks the row `BLOCKED_ON_USER` at once (`dirty_worktree`) with the cause named in a `dirty check unavailable:` breadcrumb, instead of reverting it to PENDING. Transient or unrecognized failures (an unreadable, invalid or empty `clients.yaml`, a missing or non-running `git`, any `OSError`, an unrecognized non-zero `git branch --show-current` exit such as dubious ownership or a bad config, or a stray `CwError` or undecodable git output from the unsaved-work probe) defer the row, which stays RUNNING and bound, and emit one `session.needs_attention` event per episode (`paused_status: worktree_probe_unavailable`, client-scoped, no push), which `cw orchestrate watch` renders with its `reason=` and pages once per client (`cw board` shows it as the attributed client's header badge for its 24-hour feed window, though the cause is host-wide). A genuine bug in the check now propagates out of the dirty-check capture and aborts that `reconcile()` call instead of reading clean. Rows that deferred on the previous tick are captured after the others, so, within a capture pass, a persistently failing row no longer starves healthy rows of the per-tick capture cap. `cw.exceptions.UnknownClientError` (a `CwError` subclass with the unchanged message) is added and raised for an unknown client name.
- **`cw worktree gc --apply` now re-checks for unsaved work immediately before `git worktree remove --force` (#2669).** Removal used only the verdict computed during the classification pass, which spans every worktree plus a `gh` lookup each, so work saved into a worktree in that interval was force-removed. `remove_worktree_gc` now runs the same predicate classification uses (`_check_dirt`) first; a tree that gained work, or a check that could not run (fail closed, distinct log line), is skipped without removing the worktree or deleting its branch and is reported `SKIP_DIRTY`, not counted as a removal failure. `remove_worktree_gc` now returns a `RemovalOutcome` (`REMOVED`/`FAILED`/`SKIPPED`) instead of a bool, and `_is_dirty` became the tri-state `_check_dirt` (`CLEAN`/`DIRTY`/`UNCHECKABLE`). One classification change follows: a non-zero `git status` exit used to read clean when the branch and log commands succeeded (e.g. a corrupt index) and now reads `UNCHECKABLE`, so that worktree is skipped. The window is narrowed to the gap between the re-check and the remove, not closed.
- **Plan-of-record reads now run against the ticket's own client repo (#2884, follow-up to #2798).** `fetch_approved_plan_comment` gained a keyword-only `cwd`, and its four callers pass the client's repo path (`_git_dir(client)`) instead of reading whichever repo the process happens to be in: the local executor's `GithubIssuePlanFetcher` (bound at construction, so the `PlanFetcher` protocol and `FakePlanFetcher` keep their `fetch(ticket_id)` shape), `_impl_bypass_plan_available`, `_plan_is_reviewed`, and the reconcile `_plan_of_record_body`. Single-client and no-client behavior is unchanged (`cwd=None` is the ambient directory, argv identical). A client whose repo path no longer exists now yields `None` from the fetch (fail-closed) rather than reading the ambient repo. `current_gh_login` stays deliberately unscoped: `gh api user` is a per-user fact, not a per-repo one.
- **A codex fix-loop re-review now handles a delta over the codex prompt limit (#2877).** `_rereview` takes the lane's `max_prompt_chars` and runs its roles through the new shared `cw.codex_review.run_prepared_roles`, so an over-limit delta is sharded with cycle 0's planner and reviewed shard by shard; a delta within the limit keeps byte-identical prompts. A delta the planner cannot shard parks before any codex call for that cycle as `agent_block` with `retry_eligible: false`, naming the cycle, cause, file and sizes. A sharded re-review that left part of its delta unread is carried (`DeltaGap`) to the clean exit, which parks as `codex_review_partial` with `left part of its delta unread` and a `codex_delta_coverage_gap` WARNING.
- **A codex REVIEW lane no longer reports a clean review over a cycle-0 coverage gap (#2880).** When cycle 0 had a failed reviewer role or an unreviewed shard and a blocking verdict, the fix loop's re-reviews (which cover only the delta since the last cycle) could come back clean and the loop returned a clean `stage_complete` although part of the diff was never read. `run_review_with_fix_loop` now carries cycle 0's `UnreadFindings` (new `coverage_gap` property: failed roles or unreviewed shards) to the clean exit and parks as `codex_review_partial` with `retry_eligible` unset instead, logging `codex_cycle0_coverage_gap`. The refusal sits inside the loop, so blocking mode, `confirm_backend: none`, a non-independent confirm and clean mode are all covered; a run with no gap is unchanged. Rejected-only unread findings are not carried (a separate decision).
- **An event follower no longer skips events when the inbox is replaced and regrown to exactly the size it last saw (#2872).** The idle poll now compares `st_mtime_ns` as well as size, still with a single `stat` and no open or read. A replacement on a reused inode that regrows to the seen size has a different mtime, so it is read and caught by the #2824 anchor. A rewrite ending in the same filesystem timestamp tick as the last observed write remains undetectable by a stat-only poll and is accepted; closing it would cost an open and read per poll.
- **`cw doctor` now scopes its `gh` PR lookups to the right repo, and preflight reaches `gh` only through `cw.gh` (#2798).** The `wedge/repo-ahead-of-queue` check passes the task's worktree as `cwd` to `pr_exists_for_branch`, and the `timed_out-merged` check passes the session's client repo to `pr_is_merged_for_ticket` (a client missing from a populated `clients.yaml` keeps the ambient cwd), so a multi-client host no longer answers for whichever repo the process happens to be in. `cw preflight` routes `gh issue view` and `gh pr list` through the new `cw.gh.run_issue_view` / `run_pr_list` with a 30-second timeout and a "could not run (timed out or OS error)" detail on a timeout, instead of building its own `gh` argv. The ADR-0013 architecture test now also flags an argv built from a resolved `gh` path (`[gh, ...]`, a name bound from `which("gh")`, or one not passed straight to a call).
- **The dispatch codex capability probe now reports a timeout as `codex_version_probe_timeout` instead of `codex_version_unknown`, and has headroom for a slow shell wrapper (#2908).** A `codex --version` that does not finish in time used to park the ticket as "unknown version" and cache that verdict for a full 60s. `cw.executor.codex_capability_diagnosis` now returns the new `CODEX_VERSION_PROBE_TIMEOUT` token on `TimeoutExpired` (`CODEX_VERSION_UNKNOWN` stays for a non-zero exit, unparseable output or a vanished binary), and `cw doctor`'s `codex-capability` check WARNs on it with a requeue hint. The gate's budget rises from 3s to 8s (the observed warm wrapper latency is ~2.3s), and a timeout verdict is cached for only 10s, measured from probe completion, while real verdicts keep the 60s TTL. Trade-off: with a genuinely hung codex the dispatch tick now stalls up to 8s on every tick (the 10s timeout TTL is shorter than the 30s tick), where it used to stall 3s once per 60s window. Timeout parks still count toward the park circuit-breaker threshold, and a ticket already parked still needs `cw dev-queue requeue`.

- **A finalize stale-tip park no longer flips a small ticket to the large tier or asks for an operator-only release (#2911).** Finalize Step 4.0b (clean-mode `verify-tip` failure) parked with `scope.tier: "large"` for every token and inherited Step 4.0's `review_approval_park:` friction line, so the row read `computed_scope_tier: large` and `cw dev-queue show` listed only the operator-labelled review requeue. The 4.0b park now carries the Step 4.0 resolved tier and its own `friction_highlights` (`review_approval_check: <token>` plus `review_tip_check: stale (<reason>)`, the `verify-tip` JSON reason). Dispatch Rule 1 now parks every FINALIZE `review_pending_approval` sentinel stamped `stage4a_merge_gate` `BLOCKED_ON_USER` whatever its tier (a small one used to COMPLETE with no PR), including a REVIEW-stage row carrying that stamp, which the stage walk moves to FINALIZE. A new next-command rule ahead of the Step 4.0 rule lists `requeue --stage review` for a stale-tip park as runnable by an agent, with wording by reason (a review round for `commits_after_clean_round` or `no_clean_round`, otherwise a neutral tip-check note) and a large-tier note when the row is large; a row with `scope_hint: large` stays operator-only, and a park that also carries a `review_approval_park:` line stays on the Step 4.0 rule. No sentinel status, disposition or schema changes.

## [1.85.1] - 2026-11-02

### Fixed

- **A codex REVIEW lane's cycle-0 review now handles a diff over the codex prompt limit (#2867).** `run_review_with_fix_loop` takes `max_prompt_chars` and the lane binds `CODEX_MAX_PROMPT_CHARS`, so cycle 0 (fix loop enabled or disabled) shards a diff over the limit per directory and reviews it shard by shard, as `cw review confirm` has since #2864; a diff within the limit is reviewed with byte-identical prompts. A diff the planner cannot shard (one file that does not fit alone, or prompt overhead over the limit) used to raise out of the loop into the background thread's `unexpected_error` handler, which reverted the ticket to PENDING for an automatic retry that fails identically; it now parks before any codex call as `agent_block` with `retry_eligible: false`, the cause, the file and `actual_chars=<n> max_chars=<m>` in the details, and a WARNING log line. Both codex loop-round ledger records now carry the shard tally, so a sharded clean-mode loop round emits `confirm_round_sharded`. Fix-loop re-review cycles, which embed only the delta, are not sharded yet.

## [1.85.0] - 2026-11-01

### Added

- **`cw post-comment` is the one redact-and-post seam for agent-authored tracker comments (#2810).** A stage session writes its raw findings text to a file and runs `cw post-comment <ticket> --body-file <path>`: the command redacts paths and secret shapes, wraps and splits the text into comments of at most 60,000 characters (never truncated), posts them oldest first, reads each back by its comment URL and prints one eight-key JSON result. Exit 0 means posted (or, with `--emit-only --out-dir` for Linear, written to part files); exit 1 means refused with nothing public (unreadable or empty body, a non-GitHub tracker, an undetermined repo visibility, an over-long `--parts single` body, or a failed first post); exit 3 means partial, with a comment possibly public for the operator to review and delete. The finalize, review, plan and convergence-history findings posts route through it; the stage docs single-source its contract in `auto-dev.md`'s "Tracker post seam" section. The redactor moved into the package as `cw.redact_post_text` and the `.claude/scripts/redact_post_text.py` copy is gone. `cw.gh.post_issue_comment` now sends the body on stdin (`--body-file -`) instead of argv, so a long multibyte body no longer hits the per-argument size limit.

### Changed

- **The `cw post-comment` redactor now also covers Stripe restricted keys (`rk_live_`/`rk_test_`), Stripe webhook secrets (`whsec_`), SendGrid keys, Slack webhook URLs and `-u`/`--user` basic-auth flag values (including a quoted or backslash-escaped password), and a URL password containing `@` or with an empty username (`redis://:hunter2@cache`) is consumed whole (#2810).** The space-separated header form (`x-api-key abc123`) remains undetected and is named as a limit in the module docstring and the stage docs.
### Fixed

- **An event follower no longer skips an event when the inbox is rewritten twice between polls and the inode number is reused (#2824).** The inbox follower (`cw event tail --follow`, `cw event wait`, `InboxFollower`) detected a replaced inbox only by inode and size, so on ext4, where a second rewrite can be handed the first's freed inode number, it read incrementally from a stale offset inside the rewritten file and silently dropped an event. Each follower now verifies the last 256 consumed bytes before the offset in the same read as the incremental read; a mismatch logs `inbox replaced or truncated (... , anchor mismatch)` and re-resolves from the last delivered event id, preserving at-least-once delivery. Idle polls stay stat-only. The ext4 reuse is inferred from the failure shape, not reproduced; the regression test uses an in-place rewrite. The two auto-prune composition tests (`TestAutoPruneFollowerComposition`) now arm their threshold from the measured on-disk size, so exactly one prune fires and a spy asserts it; one of them never pruned before.

## [1.84.0] - 2026-11-01

### Added

- **Opencode REVIEW lanes now run the converge-to-clean review (#2806).** On a `review.convergence: clean` client an opencode REVIEW spawn is no longer blocked with `clean_review_unsupported_backend`: it gets a separate clean-mode prompt in which the opencode agent drives the convergence ledger itself with the existing `cw review converge` commands stamped `--loop-backend opencode` (`config` guard, `init`, `status` and its `next_action`, findings-form loop rounds recorded before fixing, the confirm round, `finalize`). The confirm round is one foreground `timeout 600` call to `cw review confirm --backend <ledger confirm backend>` with a 600000 ms tool timeout; an overrun parks `agent_block`, never `confirm_backend_unavailable`. New opt-in `cw review converge record-round --defer-should-fix` records a verdict payload's SHOULD_FIX findings as deferred (non-gating) and an undecided MUST_FIX as a fix, the rule the codex confirm gate already applied (now shared as `cw.review_convergence.decided_finding` / `decide_verdict`); a findings payload with the flag is a usage error. The blocking opencode REVIEW prompt is byte-identical. `cw doctor` now reports a clean opencode lane as `[OK]`; the `local` (aider) lane stays blocked. No schema change, no new blocker reason.

### Changed

- **`cw review history` no longer shows a voided finding it cannot prove is the row's (#2818).** A ticket id is unique per client, not globally, and a `review.finding_voided` event carries no client, so a content match alone could expose another client's operator comment id and original rejection rationale when two clients shared a ticket id. An event is now shown only when a row record's rationale starts with the producer's `VOIDED_RATIONALE_PREFIX`, the event's operator comment id and a space (was: a substring test, skipped entirely for un-prefixed records, so an ordinary rejection or a row disposition passed uncorroborated). A match against an un-prefixed record is not rendered; `notes` counts it separately as "match a record of this row by content only". The accepted trade-off: an own void whose record kept its first, un-prefixed rejection now shows as that count instead of a `voided` entry. `VOIDED_RATIONALE_PREFIX` is now a public constant of `cw.review_adjudication` that builds the producer's rationale template, replacing a hand-copied string in the reader. Internal: `cw.review_history` is now a package of six submodules with unchanged import paths.
- **Opencode-lane clean clients now send each confirm round to Claude by default (#2806).** opencode has no confirm family, so an unset `review.confirm_backend` resolves to `claude` on an opencode lane, with the same Claude reviewer sandbox and prompt payload as the codex lane. `confirm_backend: codex` is not an opt-out there: it is independent of the opencode loop and sends the same context to Codex instead, so only `confirm_backend: none` avoids egress, and it forfeits the independent round (the ledger converges on the agent's own loop round alone). Tickets already parked on `clean_review_unsupported_backend` from an opencode lane begin this egress on their first requeue after the upgrade; set `review.confirm_backend: none` before requeueing to avoid it. Confirm spend stays uncapped (ADR-0021). `cw doctor` adds a default-on egress note to an opencode lane with `confirm_backend` unset.

- **The Claude confirm reviewer's prompt describes its own output channel and tools (#2808).** Its output instructions no longer tell it to write to codex's `-o` output file from a read-only sandbox: it returns its document as its final structured response through the `--json-schema` envelope and holds only the read-only `Read`, `Grep` and `Glob` tools. The schema, degraded and failed rules are shared text, so the contract is identical for both backends, and the codex prompt is byte-identical. The reviewer-document persist-failure warning now names the backend (`claude review role ...` for the Claude confirm; codex output is unchanged). Internal only: `cw.codex_review._verdict._render` is now a package with one submodule per comment section, with no change to the rendered comment or to import paths.

### Fixed

- **A stale local default branch no longer widens the codex fix loop's review diff (#2823).** The codex review diff, the fix loop's pre-loop divergence baseline and the fix-cycle fence now diff from `git merge-base origin/<default> HEAD`, the base the confirm round already uses (#2800), through one shared helper, `resolve_loop_diff_base`. Before, they read the bare local `main`, so a branch that merged `origin/main` while local `main` lagged reviewed every commit the merge brought in. When `origin/<default>` does not resolve (no `origin` remote or tracking ref) the loop falls back to the bare local branch name and logs a WARNING; nothing is fetched. Blocking mode with a current local default branch is byte-identical.
- **A large diff no longer fails the clean-mode confirm round as a backend outage (#2864).** `cw review confirm` (codex backend) now checks every reviewer prompt against the codex prompt limit (1,048,576 characters) before the call. A diff over it is split into per-directory shards, each file whole and in exactly one shard, and every reviewer role reviews every shard in turn; the round is clean only when every shard is clean, and a MUST_FIX in any shard makes it dirty with that finding. The verdict carries one `shards` record per shard, the ledger round stores `shard_count` and `shards_reviewed`, a would-be-clean round with an unreviewed shard is refused (`unreviewed_shard:`), and `converge finalize` adds `confirm_round_sharded: round=<n> shards=<k> reviewed=<j>` to `friction_highlights`. A codex `input_too_large` rejection, or a single file too large for any prompt, is now exit 4 (`input_too_large` / `file_too_large`, with `actual_chars`, `max_chars` and `file` in the JSON) and parks as `agent_block`, not exit 3 `confirm_backend_unavailable`; nothing is truncated. A diff within the limit takes the unchanged path and prompts; the verdict JSON gains `"shards": []` and each run failure a `"detail"` field. The codex fix loop and the Claude confirm backend are not sharded. Sharded rounds run roles x shards calls one after another under the same 600 s foreground ceiling.

## [1.83.0] - 2026-11-01

### Changed

- **Every codex fix-loop cycle is now a clean-mode ledger round, so clean-mode codex tickets can park earlier (#2816).** On a `review.convergence: clean` codex REVIEW lane, each dirty codex pass (cycle 0 and every re-review that still has open MUST_FIX findings) is recorded on the convergence ledger as a `loop` round and charged one fix cycle. The ledger's no-progress, oscillation and `max_cycles` detectors now see the loop's own cycles, and a stop parks the loop at once as `review_not_converging` with the ledger's release hint and a `codex_loop_round_stop: decision=<d> round=<n>` friction line. **Oscillation is stricter:** a finding the loop tried to fix that the next re-review raises again after the fix commit now stops the ledger, where before the loop kept retrying for up to 5 cycles; release it with `cw review converge operator-settle` (for a false positive) or a fixing commit, then requeue. Findings the ledger already settled stay settled in every loop pass. The codex loop's divergence guard and growth budgets stay as additional guards, and the cumulative growth budget is now anchored at the run's first loop and spans every Claude-confirm re-entry instead of resetting on each one. A ledger failure inside the loop parks `codex_convergence_ledger_error`. Blocking mode is unchanged: no ledger is read or written.

### Added

- **Open pipeline PRs whose only conflict is `CHANGELOG.md` are repaired automatically (#2771).** New review recipe `repair_changelog_conflict` (default off; enable per lane or ticket under `review_recipes`, behind `review_recipes_enabled`, dispatch loop only). For a `COMPLETED` row whose PR is `CONFLICTING`/`DIRTY` and whose only conflict is `CHANGELOG.md`, it rebuilds the file as main's text plus the branch's own `[Unreleased]` bullets (never a textual merge, which `merge=union` makes silently wrong after a release), rebases the other files, checks the non-CHANGELOG diff is unchanged, runs the CHANGELOG freeze gate when the script is present in the client repo (the client's copy, `--require-tags`, never the PR branch's), disarms auto-merge first if the PR was armed, force-pushes with a lease, and re-arms auto-merge only if the review-approval and clean-mode tip checks pass for the rewritten head; otherwise the PR is left unarmed and a `session.needs_attention` page (`paused_status: changelog_repair_unarmed`, `review_tip_check: stale`) is emitted. Large-tier and clean-mode PRs therefore normally end unarmed; release them with `cw dev-queue requeue <T> -c <C> --from-completed`. Any other conflict parks with a named `disposition` on `pr.action_failed`. `pr.action_taken` is emitted only after the force-push succeeded and records the old head as `evidence_snapshot.expected_sha` and the new head as `evidence_snapshot.new_sha`. No schema change, no new event type.
- **The Claude confirm round's spend stays uncapped by decision (#2812).** Documented in new ADR-0021, `docs/dispatch-runbook.md` and `config/CONFIG_REFERENCE.md`: the confirm round and `cw review confirm --backend claude` spend Claude usage with no ceiling, with no new config key, no `--max-budget-usd` argv and no new blocker reason. The bounds are `max_cycles`, the wall-clock budget (only when passed) and the loop iteration backstop; the confirm cost is logged at INFO and not recorded in the ledger or `cw review history`. An operator who wants a cost bound sets `review.confirm_backend: none` or `review.convergence: blocking`. A docs-pin test guards the decision.

## [1.82.0] - 2026-10-30

### Added

- **Per-client `merge_gate_enabled` switch for the Stage 4a merge gate (#2851).** New `clients.yaml` key `merge_gate_enabled` (strict bool, default `true`). Set `false` and `auto-dev-finalize.md` Step 4a skips the open-PR inventory, overlap filter and `git merge-tree` probe, never parks as `merge_gate_blocked` / `prior_pipeline_pr_open`, proceeds to Step 4b and records `merge gate disabled by client config` in `friction_highlights`. Absent or `true` keeps today's behavior, including the fail-closed tooling-error paths. The value reaches headless workers through `.claude/cw-context.json`, whose `schema_version` is now 16 (a context without the key behaves as `true`). Operator-only (ADR-0020): `cw lane set` / `cw config lane set` refuse it and a dispatch worker cannot write it. `cw doctor` lists each client with the gate off as `merge-gate/<client>` (`[WARN]`). The `merge_gate_ignore_paths` "regenerate, don't hand-resolve" reminder is kept when the gate is off. Risk: with the gate off, a PR that conflicts with an open sibling is created anyway and whichever merges second needs a manual rebase. There is no fleet-wide switch; set it on each client.

## [1.81.0] - 2026-10-30

### Added

- **Claude confirm findings now feed back into the codex fix loop (#2807).** On a clean-mode codex REVIEW lane with the codex fix loop enabled, a Claude confirm round that finds MUST_FIX findings after a codex loop no longer parks the run: the detached `cw codex run` driver re-enters the codex fix loop in the same session with those findings as seeds (they reach the first fix prompt and the codex re-review), then runs the confirm again. A requeue after such a park seeds its first loop the same way. Findings an operator settled, SHOULD_FIX and operator-actionable findings are not seeded. Each seeded loop logs `claude confirm feedback re-entry` and adds a `claude_confirm_feedback: round=<n> findings=<k>` friction line. The ledger's `max_cycles` stop (each dirty confirm is charged one fix cycle) and oscillation end it, as does the wall-clock budget when one is passed (`cw codex run --wall-clock-budget-seconds`; dispatched lanes pass none, so there the `effective_max_cycles + 1` loop-run backstop is the last bound); the worst case is `effective_max_cycles + 1` codex loop runs. A requeue that finds the ledger `awaiting_confirm` at HEAD runs only the confirm and returns before any loop, so a dirty confirm there still parks; the next requeue seeds the loop. New per-client key `review.confirm_reentry` (default `true`, inert in `blocking` mode); set `false` to keep the park on the first Claude MUST_FIX. `.claude/cw-context.json` is unchanged. The `--override-must-fix` refusal on a non-converged clean-mode ledger now names the settle-then-requeue exit. Internally, the codex review's verdict-persist helpers move from `cw.codex_background` to the new `cw.codex_review_persist`, and `cw.review_convergence` gains `load_round_verdict`.

### Changed

- **Scope tier is a risk classification, not a size (v4).** `Small` now means no forbidden-area touch at any file or line count, and `Large` means a forbidden area (`migrations/**`, auth/security core) was touched; CI/CD pipeline files and shared base classes are no longer forbidden areas, and the `.github/workflows/**` content gate is retired from the default set (it still applies under `/auto-debt`'s `--forbidden ci`). Size becomes the advisory `large_diff` (over 10 files or over 500 lines, defined once in `auto-dev.md`): it selects the Opus impl model (a Large tier still selects Opus on its own) and the full Stage-3 reviewer set, blocks the sparse re-review skip, and is logged in `friction_highlights`, but never changes the tier or parks a gate. The `**Scope tier:**` marker format, the sentinel `scope` block, `scope_hint`, and the gate-recipe predicates are unchanged; the recipes already released size-only Large parks, so the prose now says what the reconciler did. The Python ship path still sizes a sentinel from its measured numbers when it resolves without the plan marker (`cw.plan_files.resolve_review_scope_tier`; the review gate recipe passes no plan text on purpose and releases any park whose sentinel reports `forbidden_touched: false`); retiring that is #2846. `/auto-debt`'s `--scope-limit small` rejects forbidden-area tickets only.
- **Clean-mode review vocabulary is defined once: internal consolidation, no behavior change (#2817).** `ReviewConfig.is_clean` is now the one clean-mode predicate. `CODEX_REVIEWER_LABEL` lives in `cw.codex_review`. The confirm-outage causes (`binary_missing`, `backend_error`, `crash`) are named constants in `cw.review_convergence` (`CONFIRM_FAILURE_CAUSES`). The codex and Claude review lanes share one per-role budget helper. The clean-confirm gate's tuples are built by keyword. Output, warning text, CLI help and exit codes are unchanged.

## [1.80.1] - 2026-10-29

### Fixed

- **Clean-mode loop and confirm rounds now review the same diff (#2800).** The Claude-native confirm round (`cw review confirm`) used to diff from the ledger's fork point, which the Claude-native prose computes once at Checkpoint 2; on a branch that later merged the default branch, that base still pulled every merged-in commit into the confirm diff and produced false-positive findings. The convergence ledger gains an optional `diff_base` field (`schema_version` stays 1; `fork_point` stays the identity key), pinned by the new `cw review converge diff-base` subcommand: it fetches `origin/<default>`, computes `git merge-base origin/<default> HEAD`, records it when it changed, and prints `{diff_base, default_branch, previous, changed}`. Claude-native loop rounds, `cw review consolidate --base` and `cw review confirm` all diff from that pin, and `/auto-dev-review` re-pins at every `loop_round`, every clean-mode re-review and immediately before the confirm call; the codex fix loop's own diff is unchanged (tracked as a follow-up). `cw review confirm` fails closed with exit 1 on a pinned `diff_base` that is not a commit, not an ancestor of HEAD, or no longer the live merge-base. The codex lane's Claude confirm already diffed from the live merge-base; the change there is hardening: it re-derives the pin from the live merge-base and records it on every gate pass that writes the ledger (converged and stopped ledgers are left untouched), and parks as `codex_convergence_ledger_error` only if verification of that re-derived pin still fails. A ledger written before this change is back-filled from the live merge-base and recorded, including by `cw review confirm` itself and by the codex gate, so a ticket mid-review at upgrade needs no operator action.
- **Clean-mode `no_progress` no longer stops a steeply declining loop on a one-finding tail (#2811).** A window whose smallest new-accepted count is 1 or less is never a stall, so a series such as 14, 6, 5, 1, 1, 3 continues. 3, 3, 3, 2, 3, 4, 9, 3, 3, 3 and 5, 5, 5 still stop, `max_cycles` still bounds the loop, `no_progress` release is unchanged, and the queue-peek PEEK verdict follows the same function. A series rising from 1 (1, 2, 3, 4) now stops one round later.
- **Clean-mode finalize no longer parks a converged ticket for its own sync merge (#2815).** A merge of `origin/<default>` made after the last clean round now counts as the same reviewed tip when it changes none of the files in the branch's own diff; `CHANGELOG.md` and `merge_gate_ignore_paths` entries are not counted. Any non-merge commit, a merge that touches a branch file, a rebase, a merge of another ref and any unreadable state still park. The accepted JSON of `cw review converge verify-tip` / `finalize` gains `default_merge_tolerated: true` when this applied. New per-client key `review.default_merge_tolerance` (default `true`); set `false` to keep the strict rule for every merge. `.claude/cw-context.json` stays schema v15.

## [1.80.0] - 2026-10-29

### Added

- **Clean-mode REVIEW lanes that write no convergence ledger now fail closed (#2797).** Under `review: {convergence: clean}`, a REVIEW-stage spawn on the `opencode` or `local` (aider) backend is blocked in the executor's pre-flight, before any agent runs, with the new `blocker.reason` `clean_review_unsupported_backend` (`stage3_review`, not retry-eligible, BLOCKED_ON_USER; `blocker.details` names the backend). Before this, those lanes ran a full review and then every ticket parked at finalize's `verify-tip` with no clean round, and a requeue could not clear it. A bare `cw dev-queue requeue` does not clear the new block either: set `review.convergence: blocking`, or give the lane a `claude-native` or `codex` REVIEW executor, then requeue. A new `cw doctor` check, `review-convergence/<client>/<lane>`, lists each lane of a clean client: `[OK]` with the confirm backend and `max_cycles` for claude-native and codex lanes, `[FAIL]` (non-zero exit) for an opencode, `local` or unrecognized REVIEW backend, and `[WARN]` for a lane whose `pipeline.stages` omits `review`. Blocking clients are unchanged and are not listed. `cw.review_convergence` gains `clean_mode_supported(backend)`, the one predicate both use.

- **Claude-side confirm round for codex-lane fix loops (#2791).** Under `review: {convergence: clean}`, a codex REVIEW lane now writes the convergence ledger: the detached `cw codex run` driver records the clean codex loop round, then runs an independent confirm round on Claude (one `claude -p` call per reviewer role, read-only `Read,Grep,Glob` tools, `--permission-mode dontAsk`, empty settings sources so no operator or project hooks run, `cwd` at the task worktree), so finalize's `verify-tip` finds a converged ledger instead of failing closed. A requeue after a Claude outage resumes at the confirm without re-running the codex loop. The same runner is exposed as `cw review confirm --backend claude` (the default stays `codex`). Two new `blocker.reason` values: `codex_convergence_ledger_error` (a ledger, git or file step failed after a completed codex review; retry-eligible, charged) and `codex_review_worktree_mutated` (a Claude reviewer changed the worktree; not retry-eligible). A Claude-built verdict is posted under `## Claude Review Verdict`, and a Claude blocker's `details` start with `backend=claude;`. Under clean mode, `cw dev-queue approve --override-must-fix` is refused until the worktree holds a converged ledger for the ticket. The opencode REVIEW lane on a clean client is now blocked before any agent runs (`clean_review_unsupported_backend`, #2797) until #2806 wires it into clean mode, and Claude confirm findings are not yet fed back into the codex fix loop (#2807). `cw review converge init` (which the codex-lane driver also uses) now re-stamps an open ledger's `confirm_backend` and `confirm_not_independent` from the current `review.confirm_backend`, so an operator opt-out or backend change takes effect on the next init or requeue; this also applies to the Claude-native `cw review converge init`.

- **`cw review history` replays a ticket's review rounds (#2790).** A read-only view of one ticket's review, round by round: reviewers, reviewed sha, new findings with their MUST_FIX/SHOULD_FIX split, fixes dispatched, findings settled with their rationale, and wall time, plus the stop, releases, row disposition records and voided findings. It reads only existing records (the converge ledger and its per-round verdict files, else the session's `AUTO_DEV_RESULT`), never fails on bad data (every degradation is a note), and shows an event only when it can be tied to the row, since ticket ids are unique per client, not globally. `--json` emits the new `review-history` schema (`cw schema show review-history`).

### Changed

- **Finalize ship-it review findings now reach the regressed IMPL run (#2794).** When a FINALIZE `/prep-pr` BLOCK's `gate:` is the ship-it step (or `Step 7 max review cycles`) and its `details:` carries `MUST_FIX`, finalize's main session posts the findings to the ticket as an agent-authored `## Blocking Review Findings` comment under `### Finalize ship-it gate findings`, then runs `cw signal-park`; the sentinel stays `agent_block` and Sub-rule 5a still regresses to IMPL. The text is path- and secret-redacted first by the new stdlib-only `.claude/scripts/redact_post_text.py` (fail closed: no redactor, no post), split into 60,000-character parts and never truncated, then read back and compared byte for byte. The IMPL appendix's new regress findings carve-out passes that one post (exact header, sub-heading, agent marker and the poster's tracker identity, read from the entry's `author.login`; Linear has no comparable identity field, so it fails closed) to the Stage 2 agent as labelled evidence carrying its own post timestamp, which the agent checks against the current code, not an operator instruction; every other agent-authored comment stays dropped. No `src/cw` change.
- **Codex-lane clean clients now send their diff, plan and ticket context to Claude by default (#2791).** A codex-lane client already on `review.convergence: clean` with `review.confirm_backend` unset starts running the Claude confirm round on upgrade, under the operator's own Claude login. The prompt carries the diff, the approved plan (`.cw/plan.md`), the ticket title and body, the ticket's comments (every comment the pipeline did not post itself, fetched live from the tracker), the finding dispositions an operator already settled, and the repo's review configuration (reviewer agent specs, `.claude/review-extras.md`, the `CLAUDE.md` quality gates and ruff settings). The reviewer's file tools can read any file under the task worktree, untracked and gitignored files included. Opt out with `review.confirm_backend: none` or `codex`. With the codex fix loop disabled, a clean-mode codex lane now also runs the unpushed-HEAD guard (one self-heal push, else a `codex_unpushed_at_exit` park) before it reports clean.
- **`cw.queue_peek` is now a package: module split, no behavior change (#2793).** The 1012-line `src/cw/queue_peek.py` becomes `src/cw/queue_peek/` with one submodule per concern (`locate`, `parse`, `ladder`, `rows`, `render`). Code moves verbatim and every `cw.queue_peek.<name>` import path still resolves. Tests that patch `CW_STATE` / `CLAUDE_PROJECTS` now patch `cw.queue_peek.locate`, and patches on names `build_peek_rows` / `format_row` look up now target `cw.queue_peek.rows`.

## [1.79.0] - 2026-10-28

### Added

- **Converge-to-clean review mode for the Claude-native review stage (#2787).** A client can set `review: {convergence: clean}` in `clients.yaml` (default `blocking`, which is unchanged byte for byte) so `/auto-dev-review` and `/prep-pr` re-review the full diff after every fix cycle until a round returns no new accepted findings, instead of stopping after a fixed cycle count. A new `cw review converge` command group (`config`, `init`, `suppress`, `record-round`, `confirm-failed`, `status`, `history-comment`, `verify-tip`, `finalize`, `operator-settle`) keeps round state in a durable per-worktree ledger, and `cw review confirm` runs one independent codex confirmation round before the stage can report converged. Two new `blocker.reason` values: `review_not_converging` (a `no_progress` or `oscillation` stop, released per stop as documented in the dispatch runbook) and `confirm_backend_unavailable` (the confirmation backend is down: an uncharged, requeueable park). The sentinel's `review` object gains five optional fields (`convergence_mode`, `rounds_run`, `converged`, `final_round_clean_sha`, `confirm_backend`), and finalize gains a strict Step 4.0b final-tip check. `.claude/cw-context.json` is now schema v15 and carries the client's `review` settings.

### Changed

- **`review.had_real_commit` is now a named tri-state, and the sentinel contract is `schema_version: 9` (#1745).** The field changes from `bool | null` to `"committed" | "no_op" | "unknown"` (default `"unknown"`), so an unknown commit outcome can no longer be read as "no commit" through truthiness; the codex verdict renderer now shows its UNVERIFIED headline only for `"no_op"`. Retyping an existing field is a §8 bump in `docs/headless-contract.md`, so the parser accepts versions 1 through 9 and dispatched workers are told to stamp 9. Legacy `true`/`false`/`null` values, in stored sentinels and in `.claude/review-verdict.json` files written before the upgrade, are still accepted on read and mapped to `committed`/`no_op`/`unknown`. Upgrade note: restart `cw dev-queue serve` immediately after merge, before further worker sessions complete. A loop still running the old parser rejects the new string values: a sentinel parses as `validation_failed`, and a MUST_FIX override refuses the review verdict.
- **Direct `gh` callers consolidated into `gh.py` (#1284).** `cw doctor`'s repo-ahead-of-queue check now uses `gh.pr_exists_for_branch`, and worktree GC's PR lookup now uses `gh.fetch_branch_prs`. The architecture test's allowlist of direct `gh` subprocess callers is now `cw/gh.py` only. Worktree GC now requires `url` in the PR payload (a payload without it is treated as a transient error and the worktree is kept) and asks gh for 5 PRs instead of 1.

## [1.78.2] - 2026-10-27

### Fixed

- **The `cw-smoke-test` Step 3 completion poll no longer fails on its first empty read (#1119).** `cw event tail --json` prints the literal `[]` when no event matches yet, which is the normal state while the worker runs, and the skill's `jq -r 'select(.payload.session_id == ...)'` exited 5 (`Cannot index array with string "payload"`). The filter now starts with `objects |`, which skips the `[]` and still returns the matching event. A new test runs the filter from the skill file through `jq` for the empty, matching and non-matching cases. Reported with a reproduction by an outside contributor on #1119.

## [1.78.1] - 2026-10-25

### Fixed

- **A large ticket on a codex review lane parks for review approval instead of shipping without one (#2767).** The codex review set its tier from `scope_hint` alone, so a ticket that was large by its plan but had no hint completed review as small and went on to finalize. It now resolves the tier in the Claude review's order (the `**Scope tier:**` line in `.cw/plan.md`, then `scope_hint`, then the measured diff, small being at most 10 files and 500 lines), parks a large ticket as `review_pending_approval`, and blocks as `scope_tier_unresolvable` when no source yields a tier. `cw dev-queue approve` on a review gate now records who approved which reviewed head on the row (`review_approved_at`, `review_approver_kind`, `review_approved_sha`; dev-queue schema v48, no migration needed), prints it, and passes it to the worker as `queue_metadata.review_approval` (cw-context schema v14). The row is saved first and the audit event is best-effort: if the event cannot be written the approval stands, a warning is logged, and `approve` says so and exits 0. The `dispatch.scope_routing_decision` `gate_release` event gains `approver_kind` and `reviewed_sha`, which outlive the row record when a regress clears it. A new headless finalize Step 4.0 runs before a PR is created or an open one is armed: it ships a large ticket only when that approval is recorded and its reviewed head is still in the branch history with nothing but merges of the default branch after it, and otherwise parks as `review_pending_approval`. `approve` is still refused at finalize; `cw dev-queue show` lists the release, the operator-only `requeue --stage review`, which returns the ticket to review for a fresh approval. `auto_approve_clean_review` releases a review gate only when the review's measured numbers confirm the large tier and no `scope_hint` says small; a ticket that is large by its plan line alone is left for the orchestrator. A large ticket approved before this change, or with a commit after its approval other than a default-branch merge, parks once at finalize and goes back through review.

## [1.78.0] - 2026-10-25

### Added

- **A repo can set its own `/prep-pr` gate ceilings, and a gate that already passed at the same commit is not re-run (#2758).** `quality_gates.timeouts.<gate-name>: <seconds>` in `.claude/project-config.yaml` overrides the built-in ceiling, matched by longest hyphen prefix like the built-in table (`pre-commit` covers `pre-commit-run-2`). A value above the Bash tool's 600 s foreground cap is clamped to 600, and `gate-timeout` now also prints `source`, `configured_s`, `clamped` and `note` (additive fields). An invalid value or malformed file falls back to the built-in table with a warning; without PyYAML only the canonical block shape is read. This repo sets `pre-commit: 600`. The new `prep_pr_state.py gate-pass record|check <gate>` stamps a gate as passed at `HEAD` on a clean worktree, bound to the command `detect-gates` reports for it; Step 7 checks the stamp first and skips the gate when the SHA, the clean tree and the command all still match, records the skip on the stamp, and Step 10 lists it from `status` (`gate_skips`). Stamps live in the worktree's state file, so they do not cross worktrees, and a gate that timed out has no stamp: the 600 s ceiling, not the skip, addresses a first-pass timeout.
- **`cw dev-queue status` lists PENDING tickets held by dispatch (#2516).** A new "Pending tickets held by dispatch" block names each PENDING row the loop keeps skipping for a per-ticket reason, with the run length and age (`acme: 49: worktree_occupied x103 (last 12s ago)`, `[stale]` past 90s). `status --json` gains an additive per-client `pending_skips` list (`ticket_id`, `skip_reason`, `consecutive`, `first_at`, `last_at`, `stale`), and a client with a held row but no tick still gets an entry. The count is derived from the event inbox; nothing new is recorded.
- **`cw doctor` reports `wedge/pending-worktree-occupied` (#2516).** Advisory only: a PENDING row skipped as `worktree_occupied` on 60 or more consecutive fresh dispatch ticks, with a recipe to inspect the holder. It does not change the exit code, and `cw doctor --reap` changes nothing for it.

### Fixed

- **A review finding that sets `no_diff_anchor` beside a concrete `file` or line is accepted instead of rejected as `schema_invalid` (#2180).** The rejection force-parked the pass as `review_blocked` for a finding the reviewer had stated correctly, and nothing resubmits a rejected finding. `Finding` now folds the cited location into `suggested_fix` as a `Fix location (reviewer-cited, outside the diff): path:start-end.` prefix and resets itself to `file: "N/A"` with null lines, so every consumer keyed on that shape is unchanged. Stray lines beside `file: "N/A"` are dropped. A blank `file` is still rejected, and `_rescue_findings` logs one `#2180` warning per such finding so the reviewer's concrete anchor stays visible.
- **`cw dev-queue status` no longer lets a per-ticket dispatch tick replace a client's tick line (#2516).** The "Last dispatch tick per client:" footer and the `--json` tick fields now come from client-wide ticks only, so `pending=` and `skip=` stop flipping to a counter-less per-ticket event.
- **A ticket that keeps hitting the same merge gate backs off instead of flapping (#2717).** A `merge_gate_blocked` park, or a `prior_pipeline_pr_open` blocker under any status, now holds the row off the claim screen for 60 s, doubling to a 900 s cap, for each consecutive park with the same status, reason, blocking PR, stage and branch HEAD. A different fingerprint restarts the run, and any other routed outcome ends it. The page's `breadcrumbs` gain `occurrence=N next_eligible_at=<ISO>`. The run lives in the new `TicketTask.gate_block` field (dev-queue schema v47, no migration needed). `cw dev-queue requeue` bypasses the wait and the `reap_policy: auto` Variant B release clears it, both keeping the count; neither erases a usage-limit or spawn-error window on the shared `next_eligible_at` clock. The delays are fixed; set the per-client `gate_block_backoff_enabled: false` to disable the backoff, which also releases a gate wait already stamped on a row.
- **`cw dev-queue show` no longer offers `approve` where `approve` refuses (#2760).** A `blocked_on_user` row parked at the last stage of its lane pipeline, for example finalize with disposition `review_pending_approval`, now lists `requeue --stage finalize` as its only release path; for a `scope_hint: large` or finalize-hold gate that requeue is labelled operator-only and described as releasing the gate and shipping. A human-kept `blocked_on_user` row that `approve` cannot take because no bound session is at the approval gate (a `scope_hint: large` plan or review approval whose session is not at the gate, or a row with no recorded session) likewise lists the labelled `requeue --stage <stage>` instead of a refused `approve`. A row whose stage is missing from its lane pipeline lists `show` plus the plain `requeue` (which both `approve` and `requeue --stage` do not accept but plain `requeue` does), labelled operator-only for a human-kept row. Each `next` entry in `show --json` gains the additive field `operator_only` (true for a human-kept gate's command), and the attention stream shows any human-gate release command as `HUMAN GATE: cw dev-queue show ...` and resolves the lane and global human opt-in the way `show` does. `tasks`, refusal hints and the attention stream agree. A new walk test checks every command `next_commands` lists against the verb's own guard. Known remaining gap: the must-fix "ship it under the override" step lists `requeue --stage finalize` even when finalize is not in the lane pipeline (#2765). Parking a large-scope review approval at REVIEW instead of FINALIZE is deferred to #2762.
- **`cw dev-queue approve` refuses inside a dispatch worker (#2776).** It records plan, review, scope-drift and MUST_FIX-override approvals; a worker could mint its own. It now exits non-zero, records nothing and names the orchestrator session, as `resolve` and `review settle` do. `revoke-plan-approval` stays callable by the plan-stage worker. `requeue --stage <forward>` is a known residual release path and is not guarded here.

## [1.77.2] - 2026-10-25

### Fixed

- **Usage limits worded without "hit" are now detected (#2220).** `USAGE_LIMIT_RE` only matched "You've hit your ... limit", so a spawn, transcript or reconcile scan missed `Usage limit reached`, `usage limit; resets <time>` and `Usage limit reached · limit resets <time>`, and treated a usage-limited worker as an ordinary failure. The wordings now live as rows with provenance in the new `cw._usage_limit_patterns` table and are joined into the same `USAGE_LIMIT_RE`. Reset-bearing rows are anchored by lookahead on a clock time and the bare `Usage limit reached` row skips quoted or backticked mentions, so prose such as "rate-limit resets 3pm" does not match. The non-blocking `until your limit resets at <time>` and `Your <model> limit resets <time>` notices are deliberately not matched: the worker keeps running after them.
- **Runtime messages no longer name `cw` commands that do not exist (#2703).** The `wedge/repo-ahead-of-queue` recipe told operators to run `cw spawn-complete <ticket>`, and `cw peek` pointed at `cw post-mortem`; neither command exists. The wedge recipe now reads `cw spawn complete <session_id> --status shipped` (with a `<session_id>` placeholder when the task has no session recorded), `cw peek` names `cw session result` / `cw session show`, and the duplicate-lane error from `cw orchestrate start` names `cw spawn close <id>` instead of `cw spawn complete <id> --status completed`, whose `completed` is not a valid `--status`. A new walker in `tests/test_cli_surface_conventions.py` parses every `src/cw/**/*.py` runtime string and fails when a `cw ...` mention names a command the Click tree cannot resolve.
- **`cw dev-queue approve` no longer warns of a ticket-body edit when only a trailing newline differs (#2761).** The plan stage hashed the ticket body by hand, and a newline added on the way in made every approve report drift on an unedited body. Approve and a new `cw body-sha` command now share one function, `cw.plan_fingerprint.compute_body_sha`, which strips trailing whitespace before hashing. `cw body-sha TICKET -c CLIENT` fetches the GitHub body; `cw body-sha --body-file PATH` (`-` for stdin) hashes a body the worker wrote to a file, which is the Linear path. Every failure exits 1 with nothing on stdout. The plan-stage prompts now tell the worker to persist the command's output verbatim and never hash by hand. A draft persisted with the old hash warns once more at approve, or takes the full re-scan; the next plan round rewrites the marker.

## [1.77.1] - 2026-10-19

### Docs

- **A tracked `cw-orchestration` skill maps every queue state to the `cw` command that releases it (#2698).** The skill moves into this repo from the global config repo and is rewritten: a state-to-command list that defers to `cw dev-queue show`'s `next:` line and marks each entry orchestrator-run or operator-only, command semantics for `cw dev-queue wait` (exit codes 0-5 and 124), `cw orchestrate watch`, `cw preflight`, `cw lane set`, `cw config concurrency set` and `cw review settle`, and cited cw hazards. A doc test resolves every command and flag in it against the live CLI and checks its first commands against `next_commands`. After upgrading, run `scripts/install-skills.sh` so `~/.claude/skills/cw-orchestration` links to the tracked copy.
- **Orchestrator skills hold one silent Monitor and stop timer polling (#2698).** `orchestrate-sprint` loads `/cw-orchestration` first, reads cw state through `cw dev-queue show`/`tasks`, `cw queue peek` and `cw session result`, bans `ScheduleWakeup`, cron and sleep polling, emits a `CKPT` line only when something changed, and adds `resolve`, `move` and the ADR-0020 standing authorization to Decision ownership. `cw-followup` and `cw-fanout` release parked rows with `cw dev-queue resolve` or `requeue` instead of a refused `cw dev-queue add`, and `cw-fanout` replaces the `dev_queue.json` hand-edit with `requeue --reset-attempts`. `harden-ticket` takes flagged and twice-parked tickets, and `/handoff` gains an orchestrator section that carries state, not recipes.

## [1.77.0] - 2026-10-18

### Added

- **`cw preflight TICKET -c CLIENT` runs the dispatch pre-flight checks (#2697).** It replaces the `cw-smoke-test` skill's preflight script with a built-in command: the same checks and the same JSON object on stdout (`ok`, `ticket_id`, `client`, `repo`, `repo_root`, `tracker`, `checks`), exit 1 when a hard check failed. `--repo OWNER/NAME` overrides the slug derived from the client's `origin` remote, and a leading `#` on the ticket is stripped. With no `clients.yaml` the repo root is the nearest ancestor of the current directory holding `.git`, so it works from a linked worktree.
- **`cw lane set` (alias `cw config lane set`) changes a lane's `max_parallel` or `attempt_ceiling` (#2697).** `cw lane set CLIENT LANE KEY=VALUE...` (or `LANE KEY=VALUE... -c CLIENT`) rewrites `clients.yaml` in place, keeping its comments, prints each change as `old -> new`, and applies several assignments together or not at all; `KEY=null` removes the key so the lane inherits. Every other key is refused with the supported-key list, including the gate keys `signoff` and `finalize_gate` (human opt-in gates, ADR-0020), `reap_policy`, the guard toggles and `paused` (use `cw lane pause` / `cw lane resume`). It refuses inside a dispatch worker.
- **`cw config concurrency set ceiling=N -c CLIENT` and `clear ceiling -c CLIENT` set one client's dispatch ceiling override (#2697).** The override is kept with its other per-client fields, `cw config concurrency get -c CLIENT` reports it as `source: override`, and both forms refuse inside a dispatch worker. Without `-c` the commands behave as before.
- **A `lane.config_changed` audit event records every change made by `cw lane set` and the client-ceiling setter (#2697).** Payload `{client, lane, changes: {<key>: [<old>, <new>]}}`, with `lane` null for a client ceiling and only changed keys listed. Refusals, validation failures and no-ops emit nothing. The event is written after the config file is replaced; if it fails, the command says the change was applied.

### Changed

- **The `cw-smoke-test` preflight script is removed; use `cw preflight` (#2697).** Its `--client` option defaulted to `claude-workspace`; `cw preflight` has no default and requires `-c CLIENT`.
- **Orchestrator-run skills no longer prescribe command substitution, shell loops or `--jq` (#2697).** `cw-fanout`, `cw-followup`, `cw-validate-result`, `cw-session-watch`, `sprint-buildout`, `orchestrate-sprint` and `queue-issues` now run one plain command per Bash call and say which field to read from the printed JSON. The `cw-followup` merge-gate recovery copies `fork_point_sha` verbatim and pushes with `--force-with-lease` only after `git merge-base --is-ancestor` passes and `git cherry -v` shows no `+` line. A new doc lint enforces the rule. One fence is exempt: the `cw-session-watch` arm-automerge recovery fence, a merge-safety control whose rewrite is tracked in #2753.

### Docs

- **Orchestrator permission allowlist (#2697).** `docs/dispatch-runbook.md` gains an "Orchestrator permission allowlist" section: the read-only `Bash(cw <verb>:*)` entries an orchestrator needs, the state-changing verbs left off on purpose, the command-shape rule, and an orchestrator bootstrap note (no context file is needed to run `cw review settle`, `cw dev-queue resolve`, `cw preflight` or `cw orchestrate watch` from a fresh worktree).

### Fixed

- **Pre-flight no longer fails with `ModuleNotFoundError: No module named 'yaml'` under bare `python3` (#2697).** The checks now run inside the installed `cw` package.

## [1.76.0] - 2026-10-18

### Added

- **`cw orchestrate watch` is a persistent, scoped attention stream for the Monitor tool (#2693).** One long-lived, silent process prints one line per event that needs the orchestrator, each ending in `| next: <command>` from the row's legal next commands, and nothing while everything is healthy. Its first stdout line is the resolved scope (`WATCH | scope | client=… | lanes=… | tickets=… | source=… | start=… | cursor=…`): by default the caller's focus-pointer lane, else the whole client; `--lane`, `--ticket`, `--all-lanes` and `--since EVENT_ID` override it. The position (and a dedupe latch) is saved in the event-bus cursor store after each printed line, so a restart or Monitor re-arm resumes losslessly. A repeated page, including the starved-lane and `dispatch_loop_stale` pages, is suppressed until a transition, requeue, lane resume or dispatch tick resolves it. A second watcher on a live scope is refused unless `--force` (a recycled pid cannot be detected). It exits 0 on SIGTERM, 130 on SIGINT and 1 on a fatal error, a refused start or a stdout write failure, always after a `WATCH | exited: <reason>` line.
- **STUCK lines for PENDING tickets that will not clear on their own (#2693).** The stream reports a PENDING ticket held by a tripped lane breaker with no auto-resume, a paused lane, or the ssh-key or disk-pressure gate once, after `--stuck-after-minutes` (default 15), with the `cw lane resume` remedy where one exists.
- **`cw dev-queue wait` takes several tickets with `--any`, gains `--stuck-after-minutes` and exit 5 (#2693).** Exit 5 (`state: stuck` in `--json`, with `reason`, `detail`, `age_seconds` and `next_command`) means a PENDING ticket's blocker will not clear on its own, or a plan/review approval result dispatch has not routed for 300 s (`handoff_unrouted`). A PENDING ticket prints throttled `WAITING | …` progress lines to stderr.

### Changed

- **`cw dev-queue wait` defaults to a 6-hour `--timeout`; `--timeout 0` means no limit (#2693).** It was 300 s. Run a long wait as a background task.
- **`cw dev-queue wait` exit 4 covers every human-kept gate (#2693):** a finalize hold and a `scope_hint: large` approval gate, as well as operator signoff. `_WAIT_EXIT_SIGNOFF` is renamed `_WAIT_EXIT_HUMAN_GATE`.
- **`cw dev-queue wait` no longer exits 2 on dispatch's own hand-offs (#2693).** A `blocked` result with `blocker.reason: fix_loop_pending_dispatch`, or a `plan_pending_approval` / `review_pending_approval` result on a row still RUNNING, keeps the wait polling until dispatch routes the row; it then exits 2 or 4 (or 5 after 300 s unrouted).
- **`cw orchestrate watch` no longer redirects to `cw board` (#2693).** The deprecated board shim is removed and the name reused for the attention stream; use `cw board` for the live dashboard.
- **The orchestrate-sprint skill's `scripts/attention_watch.py` and its `--max-idle-seconds` backstop are removed (#2693);** Phase 4 arms one Monitor on `cw orchestrate watch`, re-armed only on the Monitor's 30-minute expiry. Leftover `~/.claude-workspace/attention-stamp-*` files are no longer read and can be deleted.

### Fixed

- **The attention stream no longer wakes the orchestrator for sibling lanes, replays events, or stays silent on a stuck lane (#2693).** A lane-scoped watch resolves lane-less events through the ticket's row lane instead of dropping them, the starved-lane page no longer repeats for every sibling-lane wake, a re-arm never re-delivers what a previous run printed, and a lane whose breaker will not auto-resume now produces a STUCK line.
### Fixed

- **A re-enqueued dev-queue row's operator resolutions are always folded into the plan (#2728).** The row resolutions source identity was `row:<N>` (`N` the highest round), so a re-enqueued row whose round 1 differed could equal a surviving draft's stale applied line and skip the revision. The identity is now `row:<N>:<sha256>`, the digest covering every entry text in round order. cw computes it and delivers it as `queue_metadata.operator_resolutions_source` (cw-context schema v13; `null` when the list is empty), so the worker never hashes. The bare `row:<N>` is still accepted and stripped as bookkeeping; a draft persisted with it gets one redundant revision.
- **An opencode harvest keeps the parser's blocker reason instead of `opencode_no_output` (#2629).** When the final `AUTO_DEV_RESULT` block was real but unusable (`validation_failed`, `no_result_emitted` including a truncated frame, `status_unknown`, `schema_version_unsupported`), the harvest discarded the parser's reason and details and reported `opencode_no_output` with the log tail. The reason and details now propagate, the details prefixed `worker emitted an unusable AUTO_DEV_RESULT sentinel: `. The blocker stays pinned to the dispatched stage's entry marker and retry-eligible. When a session id is known, a diagnostics bundle holds the log tail and the details end with its `[diagnostics: <path>]` pointer. Routing is unchanged: the row still parks `BLOCKED_ON_USER`, and the `validation_failed` attempt cap still applies only to a `BlockedResult` sentinel. A log with no usable block still reports `opencode_no_output`.
- **A fix cycle no longer parks `codex_fix_dirty_start` because the review rewrote a review artifact the repo tracks (#2689).** A modified or staged tracked `.claude/review-verdict.md`, `.claude/review-verdict.json` or `.claude/review-verdict-unparseable.md` is now cw-owned: exempt from the clean-start probe, unstaged before the cycle's staged-set check and commit, and left modified in the worktree. Any other tracked modification still parks, as does a deleted, renamed or staged-new artifact. New worktrees now exclude the three artifacts via `info/exclude`. Internal: `CycleBaseline.untracked_review_artifacts` is now `review_artifacts`.

## [1.75.0] - 2026-10-18

### Added

- **Reconcile closes a stranded shipped session once its own PR is open or merged (#2715).** A live DAEMON session whose consumed `cw result emit` result is `shipped`, with no lane-occupying row bound to it (the #2524 `routed_result_session_stranded` shape), is now closed instead of only paged when its own PR is OPEN or MERGED and its drain stamp is readable, carries the session's own id and is past `fix_loop_await_deadline_minutes`. The session is marked `COMPLETED` with `reap_reason=routed_result_stranded`, its worker is stopped after the sessions lock releases, and one `session.completed` carries a new optional `pr_url`. No queue row is touched; a `signoff` or `hold_finalize` row still pins its session. The PR lookup is a lockless `gh pr list` pre-pass, at most three per tick. It fails closed: a missing, unreadable or foreign drain stamp (including every stamp written before this release) leaves the session page-only. The Stop hook's drain-stamp snapshot now records the session id for this check.
- **Reconcile parks a RUNNING row whose session record is missing (#2715).** A row bound to a `session_id` that `sessions.json` does not hold (the state write failed after launch) is parked `BLOCKED_ON_USER` as `running_row_session_lost`, keeping its `session_id`, with no unproductive charge and one page; it escalates after 45 minutes and `cw dev-queue requeue` releases it. At most three rows park per tick, and none when `sessions.json` holds no session and more than three would park. A RUNNING row with no session 30 s after its claim gets one `running_row_no_session` page and the `?no_session` advisory, and is never parked.
- **A paused lane says why and how to resume it, and a tripped breaker heals itself (#2696).** `cw dev-queue status` prints a `Paused lanes:` block (who paused the lane and when, the trip's trigger and streak, the last five spawn errors, the auto-resume time and the exact `cw lane resume` command), even with an empty queue, no tick data, or no tickets in the paused lane; a pause recorded before this release shows as `legacy, since unknown`. It also prints an `effective:` line per client (ceiling and its source, lane caps, breaker thresholds, auto-resume knobs) that flags a last tick run with a different cap, and marks a stale `skip=lane_circuit_paused` tick `[resumed since this tick]`. `cw lane ls` and `cw dev-queue show` render the same cause lines. A circuit-breaker pause auto-resumes after `lane_circuit_auto_resume_minutes` (default `15`; set to `0` to disable), doubling per consecutive trip up to `lane_circuit_auto_resume_max_minutes` (default 240), half-open: one more failure re-trips, the first probe spawn does not charge the ticket's `unproductive_attempts`, and the starved-lane page is held for the first two trips. Operator, legacy and `clients.yaml` pauses are never auto-resumed. `WorktreeError` now counts on a separate per-lane counter that trips at 3x `lane_circuit_breaker_threshold`.
- **`cw dev-queue status --json` gains `paused_lanes` and `effective` per client (#2696),** and lists a client with a paused lane even when it has no tick. `cw lane ls --json` gains a `pause` object per lane, `cw dev-queue show --json` gains `dispatch.lane_pause`, `lane.paused` gains `trigger`, `trip_streak`, `recent_errors` and `auto_resume_at`, and `lane.resumed` can carry `source: "auto_resume"`.

### Fixed

- **`cw config concurrency get --json` no longer crashes on a lane override holding a timestamp (#2696).** It exited 1 with `Object of type datetime is not JSON serializable` once a starved-lane page had stamped its debounce; the override is now dumped JSON-safe.

## [1.74.1] - 2026-10-16

### Fixed

- **`cw doctor` no longer flags operator-gated parks as dead-session wedges (#2730).** `wedge/blocked-on-user-dead-session` and its `--reap` collapse now skip `finalize_gate_held`, `stale_dispatch_gate` and `attempt_cap_blocked` rows and rows whose `blocked_reason` starts with `codex_fix_`; reverting them to PENDING only re-derived the park or re-dispatched a ticket that already has a PR.

## [1.74.0] - 2026-10-16

### Added

- **A sessions-lock timeout names its holder (#2694).** While a cw process holds `.sessions.lock` it records `{pid, cmd, acquired_at}` in it (the Click command path, never option values; best effort, cleared before release), and the lock is opened `"a+"` so a waiting contender no longer erases the record. The timeout message then reads `Recorded holder: pid <pid> (`<cmd>`), held for <n>s; confirm with `lsof <path>`.` instead of "the lock file records no PID". The bookkeeping fails open: any exception opening, reading, writing or clearing the record (a lock file this process cannot write is locked read-only) is logged at WARNING and ignored and never stops the lock being taken or released, and a naive or unparseable `acquired_at` reads as no recorded holder. The other state locks are unchanged.

### Changed

- **`cw list`, `cw status` and `cw spawn close` wait 5 s, not 60 s, for the sessions lock (#2694), then fail with exit 1 naming the holder.** `cw list`/`cw status` honour an explicit `CW_SESSIONS_LOCK_TIMEOUT_S` and otherwise fail after 5 s (no stale-state output); a legitimate hold longer than that now fails them unless the env var is raised. `cw spawn close` uses `min(CW_SESSIONS_LOCK_TIMEOUT_S, 5 s)`; nothing is queued, so re-run the command once the holder is gone. Every other bounded caller (`cw start`, `cw spawn complete`, `cw done`, `cw doctor --reap`, the serve tick) keeps the 60 s default. The bound covers the lock wait only, not reconcile's lockless pre-passes.
- **The `dispatch_loop_stale` page names why the loop is stuck (#2694).** Its `breadcrumbs` gain the last tick's `skip=` reason, `occupied=` and `running=<n>/<cap>`, and `orphan_sessions=` naming the ceiling-counted sessions no occupied row owns (at most 5, then `(+K more)`), so a lane-cap stall reads off the page. `cw dev-queue status`'s `[ORPHAN?]` annotation shares the same helper.

### Fixed

- **An invalid `CW_SESSIONS_LOCK_TIMEOUT_S` no longer silently restores the 60 s wait for these three commands (#2694)**; it yields their 5 s wait (other callers still fall back to 60 s).
- **`cw dev-queue resolve` records a plan park's answers on the row (#2702).** `cw dev-queue resolve <T> -c <client> --file <decisions.md>` appends the operator's decisions to the row's new `operator_resolutions` list (dev-queue schema v46; append-only, survives every requeue) and requeues the row at the plan stage with lane and priority unchanged, composing `cw dev-queue requeue`. The next plan-stage spawn receives the list as `queue_metadata.operator_resolutions` (cw-context schema v12) and reads it as binding resolutions with the same authority as a `<!-- auto-dev-preflight-resolutions -->` comment, so no tracker comment is needed; marker comments become mirrors. A file identical to the latest entry records nothing new. The command prints a ready-to-post relay block (`--post` mirrors it on GitHub), refuses inside a dispatch worker, and records a `ticket.resolution_recorded` event. `--approve` stamps plan approval through the same gate as `cw dev-queue approve`; the plan stage keeps it only if the revised draft's fingerprint is unchanged. The `plan-stage-resolutions-applied` line accepts `source=row:<N>`. Operational requirement: restart `cw dev-queue serve` before using `cw dev-queue resolve`. A dispatch loop older than the release that ships `resolve` rewrites the queue without the ledger and erases recorded resolutions; nothing in this release can prevent that. Detecting a stale loop is tracked in #2729.

## [1.73.0] - 2026-10-16

### Added

- **Every dev-queue refusal names the command that is legal from the row's state; `approve`/`requeue` tolerate row lag (#2692).** `approve` (plain, `--scope-drift`, `--override-must-fix`), `requeue`, `unblock` and `move` refusals now end with the row's status, stage and disposition, why it is parked when that is known, and `Run: <command>` from the `cw.dev_queue.next_commands` table that `cw dev-queue show` renders; the no-row error names `cw dev-queue add`/`tasks`. `cw dev-queue requeue` on a row that is already `PENDING` (no `--stage`, or its own stage) is now an idempotent no-op: it exits 0, stops and closes nothing, records no event, and names any daemon-live session for the ticket on stderr with `cw spawn close <sid> --requeue`. A backward `--stage` on a parked row is an inferred regress, announced on stdout with the new `regress_attempts` and the evidence it cleared; `--regress` stays accepted. Before acting, `approve` and `requeue` route a `RUNNING` row whose session already recorded its result the way the dispatch loop would (bounded at 10s, through the same `cw.dispatch.loop` read/apply halves `consume_completed_sessions` now composes), so they see the state `cw dev-queue wait` reports. `cw dev-queue tasks` gains a trailing `NEXT` column with each row's first legal command (`tasks --json` is unchanged). The runbook and GUIDE carry a "which verb for which park" list. The library defaults of `requeue_ticket`/`precheck_requeue` are unchanged (both opt-ins are CLI-only), so `cw spawn close --requeue`, `drain` and `auto_fix_ci` behave as before.
- **`cw dev-queue requeue --reset-attempts` and a visible attempt ceiling (#2695).** `--reset-attempts` zeroes `unproductive_attempts`, the counter the attempt ceiling compares, so a row parked at `attempt_cap_blocked` can run again without `remove` + `add`; raw `attempts`, lane, priority, stage and `scope_hint` are kept. The reset happens before the requeue's stage and status moves, so the `task.transition` event reports the zeroed counter, and `ticket.requeued` gains `attempts_reset: true` and `prior_unproductive_attempts` only when the flag was passed (other payloads are byte-identical). The confirmation line appends `; unproductive attempts reset (was N)` for an `attempt_cap_blocked` row with N > 0, and `; unproductive attempts reset` otherwise. On a row that is already `PENDING` the requeue stays a no-op and stderr notes that the flag was not applied. `cw dev-queue show`'s `next:` points an `attempt_cap_blocked` row at `requeue --reset-attempts`, and the `cw dev-queue tasks` UNPRODUCTIVE cell now reads `unproductive/ceiling` (`3/10`, `3/none` when the lane disables the ceiling, `3/?` when it cannot be resolved); `tasks --json` is unchanged.
- **`cw review settle` records onto the cw dev-queue row on every tracker (#2701, settle half).** A settle now merges its ledger onto the ticket's dev-queue row (`TicketTask.finding_dispositions`, under the bounded dev-queue lock, through the existing provenance-gated newest-`recorded_at`-wins merge), which every review pass reads first whatever the ticket's tracker is, so a settle on a Linear-tracked or tracker-less ticket is honoured by the next review pass with no tracker I/O. The audit events are still recorded first, then the row, then `--out` and the marker; stdout stays marker-only, and the marker is now the human-readable mirror of the row, to post with your tracker's own tool. A settle that lands on a terminal row prints a stderr note (the ledger is not carried onto a re-enqueued row), and one older than the record the row already holds for a key says so. The GitHub review pass's marker read is unchanged. `cw doctor`'s tracker detail for a `linear` or unrecognized tracker now says settles are recorded in the cw store. No dev-queue schema change. The `cw review constrain` half of #2701 is a follow-up.

### Changed

- **`cw review settle --ticket` is required, and `-c/--client` is added (#2701).** `-c` defaults from the ticket's prefix (`linear_prefix_map`) and is required for a GitHub issue number. When the row cannot be recorded the outcome depends on the client's tracker: a `github-issues` client degrades to mirror-only (exit 0, marker printed, stderr WARNING that the row was not recorded); every other tracker, including an unset or unresolvable one, now fails with exit 1 and no marker, and a missing row there is refused before any audit event is recorded. Every runnable settle hint (fix-loop guard parks, the blocking review comment's settle section, `cw review dispositions --help`, the reviewer prompt) now names `--ticket`/`-c`.

- **Human-kept gates are labelled, never routed around (#2692).** A row parked at a gate the human opted into (`AWAITING_OPERATOR_SIGNOFF`, a finalize hold, a `scope_hint: large` approval gate) now lists exactly one command in `show`, refusals and the `tasks` NEXT cell: the operator's `cw dev-queue approve`, labelled `operator-only human gate; not for an agent to run` (`HUMAN GATE: approve` in `tasks`), and never a `requeue`. A sessionless one is still refused by `approve` itself (tracked in #2718). For a codex MUST_FIX park on a ticket that carries `scope_hint: large`, `hold_finalize: manual` or `signoff: operator`, the `requeue --stage finalize` suggestion is dropped (that jump skips the REVIEW-stage gates); `show` and `tasks` also drop it for a lane or global finalize hold or signoff, while library refusals see only the row's own fields and keep the suggestion with a "this step is the human's" caveat. When `approve`'s row-lag settle routes a row straight into a human-kept gate, `approve` refuses (`its recorded sentinel was just routed`) and releases nothing; a second `approve` releases it.

### Fixed

- **Human-input parks and raw-`OSError` spawn failures no longer charge the unproductive-attempt ceiling (#2695).** A ticket whose plan stage parked for clarification round after round, or whose spawns failed on a host fault, reached `attempt_cap_blocked` without ever doing unproductive work. These no longer charge: `ambiguities_pending_resolution`, `premises_pending_verification` and `review_pending_approval` parks, `blocked` sentinels whose `blocker.reason` is `push_auth_failed`, `operator_unavailable`, `dependency_unmerged` or `impl_comments_unreadable_after_regress` (the same classifier serves dispatch routing and the phantom and stalled salvage paths), and no-worker spawn failures that are a raw `OSError` (for example a `PermissionError` or `E2BIG` from `subprocess.run` in `NativeDaemonClient.spawn_bg`, or an `OSError` while preparing the spawn files). These still charge: `plan_pending_approval`, deliberately, because `auto_adopt_clean_plan` (gate recipes, on by default) can re-claim it without a human and the ceiling bounds an adopt -> re-run -> re-park cycle (`requeue --reset-attempts` is the remedy when a long plan tail legitimately reaches the cap); `WorktreeError`; `CalledProcessError`; plain `CwError` wraps from `claude --bg` (SSH or 1Password walls, adapter failures, CLI flag breaks, a missing binary); `SpawnUnregisteredError`; `DisclaimerNotAcceptedError`; unknown spawn exceptions; the non-live hook-context conflict; `UsageLimitError`; `provider_overload`. Backoff, `spawn_error_count`, the lane circuit breaker and raw `attempts` are unchanged for every spawn exception. Residuals: a raw-`OSError` failure that is in fact deterministic per ticket is bounded only by the 300 s spawn-error backoff cap and the lane circuit breaker (no separate spawn-error ceiling is added); plain `CwError` wraps stay charged until the host- and credential-level spawn failures are typed (#2722); an orchestrator looping `drain` or `requeue` against a standing `push_auth_failed` wall is unbounded, with the `ticket.requeued` and `task.transition` events as its audit trail. A runtime auth wall inside a launched worker that dies with no sentinel still charges.

## [1.72.0] - 2026-10-15

### Added

- **`cw dev-queue show <TICKET> [-c CLIENT] [--json]` (#2691).** Prints one dev-queue row in full, one `key: value` per line with a fixed key order and nothing truncated: status, stage, disposition, blocker reason and full details, lane, priority, attempts and unproductive attempts against the resolved attempt ceiling, the bound session with its daemon-roster liveness, the last result, the stored PR state, why a PENDING row is not dispatching (labelled with its source, `row`/`event`/`last_tick`, its age and a stale marker), the approvals recorded on the row (who approved is not recorded, and tracker-comment approvals are not mirrored), and `next:` with the commands that are legal for the row as it stands. Without `-c` the one client queueing the ticket is used. `--json` emits the new `TicketView` model, registered as `cw schema show ticket-view` (`schema_version` 1). `show` takes no lock, runs no subprocess and records no event. `cw dev-queue add`, `move`, `requeue`, `approve` and `cancel` now print the same row block after their unchanged confirmation line (best-effort: a row that cannot be read prints nothing and never changes the exit code). The `--from-cancelled`/`--from-failed`/`--from-completed` and `cw spawn close --requeue` help now point at `cw dev-queue show <T> -c <CLIENT>`. The state-to-command mapping lives in `cw.dev_queue.next_commands` for reuse by #2692.

### Fixed

- **A named `Agent` spawn no longer strands a headless worker's session (#2688).** A spawn that sets a top-level `name` becomes an addressable in-process teammate: it goes idle instead of returning, stays in the Stop hook's `background_tasks`, and `cw signal-stop` therefore never completes the session (daemon never stopped, next stage blocked on `worktree_occupied`). `cw agent-spawn-pre` now refuses, in a headless worker, any spawn whose `name` is a non-blank string (exit 2, "retry WITHOUT `name`"); the type is checked first, so a named fork is refused as a fork; a blank or `null` `name` allows and a non-string one warns and allows. The refusal emits only its stderr reason, with no durable event. The kill switch is `subagent_spawn_guard_enabled`, and it is coarse: setting it `false` also turns off the #2211 fork and omitted-type refusals. Headless workers can load user-level skills outside this repo's spawn-site inventory; a skill that names a spawn is refused by the same policy, and the kill switch is the remedy. The deferring Stop now also persists `agent_spawn_stamp.entries` in `.claude/cw-context.json` (and logs it at INFO): for the first 8 entries, key names, value type names, and values only for allow-listed structural keys holding a short scalar. No free text is written, not even truncated. Follow-up #2710 widens that allow-list once a teammate entry is captured on a guard-off lane, and carries the deferred Stop-hook reap rule. The review docs' claim that a teammate "is not tracked in the Stop hook's `background_tasks` at all" is corrected: an idle named teammate is tracked, and a teammate reply still has no completion-notification path, so the review-station prohibition stands. `cw doctor --reap --routed-session-id`'s 30-minute staleness gate is out of scope and tracked in #2708. The context schema version is unchanged (`entries` is diagnostic-only and written only by the Stop hook).
- **The dead-process local harvest completes a session whose worker already ran `cw result emit` instead of refusing it every tick (#2699).** A DAEMON-origin LOCAL session (the opencode backend, for instance) whose worker emitted a terminal result and then exited stayed `ACTIVE` forever: the harvest synthesized a second result from git, the first-writer-wins door refused it (`cw result emit: refusing overwrite ... existing_source=emit_cli attempted_source=git_synthesis`), and the refused branch skipped the completion stamp, so the next tick repeated it and the dev-queue row kept holding its lane slot. Before synthesizing, the harvest now routes a still-staged `emit_cli` result to its row through `_apply_sentinel_to_task` (the authority `cw spawn close` uses, #2458) and completes the session through the normal harvest tail. A result a partial route already consumed completes the session without re-routing, a row already terminal completes it too, and a blocked result that lands the row FAILED completes it, because a dead worker will never produce another leg. A permanent stage mismatch of the emitted result now pages once (`session.needs_attention`, `paused_status=sentinel_stage_mismatch_dead_session`, built from the worker's real result) and latches the session so it is no longer re-offered every tick (#2490). A row that moved on to a non-terminal state, and a terminal result from any other authority, keep the previous refuse-and-leave behavior. cw's responsibility ends at the emitted result, never at CI, review or merge. The logic lives in the new `cw.reconcile.emitted_result`; unifying it with `cw spawn close`'s own routing helper is tracked in #2704.

## [1.71.1] - 2026-10-15

### Added

- **Orchestrator CLI papercuts (#2690).** Every `--client` option now also takes `-c` (`cw board`, `cw codex migrate-legacy`, `cw event tail`/`wait`, `cw orchestrate run`/`start`/`watch`, `cw orchestrator-start`, `cw worktree gc`). `cw dev-queue tasks` takes the ticket positionally (`cw dev-queue tasks ACM-1`, same as `-t ACM-1`; passing both is a usage error). `cw session send` takes the message positionally (`cw session send <id> "text"`; exactly one of MESSAGE, `--message` or `--message-file`). `cw session result` accepts `--json` (a no-op: the output is already JSON) and `--field PATH` (repeatable, dotted, numeric segments index lists; one field prints the bare value, several a JSON object keyed by path, a missing path exits 1). `cw dev-queue move` accepts `--lane` as an alias of `--to`. `cw config concurrency get -c <client>` also reports that client's configured ceiling and its source (`override`, `declared` or `default`) as a `client` object in `--json` and one trailing line in text mode; output without `-c` is unchanged.

### Fixed

- **Help text no longer names commands that do not exist (#2690).** `cw dev-queue requeue --from-cancelled`/`--from-failed` and `cw spawn close --requeue` pointed at `cw dev-queue show`; they now point at `cw dev-queue tasks -t <T> -c <CLIENT>`. The `cw doctor` wedge/repo-ahead-of-queue recipe named `cw spawn-complete <ticket_id>`; it now reads `cw spawn complete <session_id> --status shipped`. A new test walks the whole Click tree and fails if any `cw ...` command named in help text does not resolve, or if any `--client` option lacks `-c`. Runtime (non-help) messages that name missing commands are tracked separately in #2703.

- **Doctor wedge class 9 now says to stop the process before `cw spawn close` for aider and opencode sessions (#2663).** The `wedge/active-null-liveness-orphan` recipe named `cw spawn close <id>` alone, which does not stop a fire-and-forget worker, so following it left the process running and requeueing then started a second worker on the same worktree. For aider and opencode sessions the recipe now names the process (`<backend> pid <pid>` from the `spawn_post_launch_failed` page), says to confirm the pid before killing it (if no page names a pid, find the process running in the session's worktree, and skip the stop step if none is running), and gives the same stop-then-close steps as that page (`post_launch_recovery_guidance`, promoted from a private helper in `cw.executor.core`). codex stays excluded from class 9, and the claude-native and backend-unresolved recipes are unchanged. The backend is read from the current `clients.yaml`, so a backend change after launch yields the close-only recipe.

- **Codex review and the local runner now read the ticket from `.cw/context.json` (#2700).** Intake has always written `ticket_title`/`ticket_body`, but both readers (`_load_ticket_context` and `build_task_message`) read `title`/`body`, so the ticket text never reached a codex review prompt, the codex fix prompt or the aider task header. Both readers now read the producer's keys; the legacy keys were never written, so there is no fallback read. Behaviour changes on every intake-written worktree: (1) every codex review pass, cycle 0 and each fix-loop re-review, now runs one extra reviewer, the Product Manager Reviewer (the small-scope roster becomes Code Quality, SysAdmin, plus Product Manager), which is a new LLM invocation per pass and a new source of MUST_FIX findings feeding the fix loop. `_select_reviewer_roles` already appended it whenever ticket context was present, and the operator accepted it explicitly rather than gating it off the cached snapshot; it can be dropped later by an explicit roster/config decision (separate ticket). The role runs last under the shared wall-clock budget, so its timeout or failure yields a `CODEX_REVIEW_PARTIAL` block (retry-eligible when transient). (2) Review and fix prompts gain a `## Ticket Context` section. (3) A ticket body that carries the `<!-- auto-dev-preflight-resolutions -->` marker now suppresses the comment-sourced operator constraints in the fix loop (no `## Binding Operator Constraints` section, no `codex_fix_constraint_violation` guard), as `select_constraint_comment` was designed to; this suppression behaviour is unchanged by this entry. A contract test pins the intake example against both readers and pins the small-tier roster.

## [1.71.0] - 2026-10-11

### Added

- **Sessions and dev-queue lock holds are measured (refs #2637).** Every `sessions_lock()` and `dev_queue_lock()` acquisition is timed at the shared `_guarded_state_lock` seam: the hold (acquire returned to just before unlock), the wait, the caller (`module:qualname` of the first frame outside the lock plumbing) and, for the sessions lock, the time spent in `load_state`/`save_state` plus the `sessions.json` size. A hold or wait of at least 0.25 s is written, after the thread's outermost guarded lock releases, to a lock-free dated sidecar `lock_holds.<YYYY-MM-DD>.jsonl` in the state dir (1 MiB/day cap; holds or waits of 10 s or more still appended up to 2 MiB, with a marker line when the cap trips) and logged at DEBUG on `cw._lock_hold`. `cw doctor` has a new advisory `lock-holds` check (longest completed hold and wait in the last hour, "at least N" recorded, the aggregate state load/save share, and a `cw session prune` pointer only when that share is at least 50%), and `cw dev-queue status` prints one "Longest completed lock hold, last hour" line in text mode (`--json` is unchanged). Completed holds only. `CW_LOCK_HOLD_RECORD=0` turns recording off. No lock, rank, ordering or ADR-0019 behaviour changed, and no subprocess runs under the lock. Automatic pruning is not part of this change: #2637 stays open as its tracker, and `docs/dispatch-runbook.md` ("Reading lock-hold numbers") documents the decision rule.

### Changed

- **No reconcile act removes a worktree; docs and comments now say so and a guard pins it (#2630).** No reconcile act removes a worktree; for the phantom sweep and backstops the capture only selects the queue disposition (RUNNING -> PENDING versus BLOCKED_ON_USER), and post-lock surface stops do not read or depend on the dirt value (a merged phantom's candidacy still requires a usable capture; a miss defers it). "Destructive" here means on-disk work loss; the RUNNING -> PENDING revert still consumes a capture up to 90 s old. `tests/test_reconcile_worktree_removal_guard.py` pins the reconcile side as a tripwire; `dirty_checks.py` documents that the live helper reads helper errors as clean (fail-open, tracked in #2662). No behavior change. The principle's remaining instance, `cw worktree gc --apply` force-removing after classification with no fresh re-check, is outside reconcile and tracked in #2669.

- **The Step 2.5 gate worktree and `TMPDIR` are no longer keyed on `$CW_SESSION` (#2436, follow-up #2651).** Two concurrently dispatched headless workers whose shell exported the same stale `CW_SESSION` shared `cw-gate-wt-<id>` / `cw-gate-tmp-<id>` and overwrote each other's gate run. The gate paths are now keyed by `.claude/scripts/gate_key.py` (sha256 of the clone's git common dir plus the branch), and the destructive self-heal runs only after `gate_key.py --claim` shows no live run owns the path (owner identified by an ancestor-checked `CLAUDE_PID`, override `CW_GATE_OWNER_PID`, else the fence's shell pid). The impl pre-mutation guard invokes `python3`, the interpreter present in the impl environment. Re-run `scripts/install-skills.sh` so `~/.claude/scripts/gate_key.py` exists for client repos; until then Step 2.5 stops with `run scripts/install-skills.sh`. Documentation, a new script and tests; no `src/cw` change.

### Fixed

- **A codex, opencode or aider worker is no longer duplicated when recording it fails after launch (#2592).** When reading the launched process's start time or storing its liveness handle fails (the store is retried once immediately), the fire-and-forget spawn now keeps the session ACTIVE and bound to its RUNNING row, leaves the process running, pages `session.needs_attention` (`paused_status: spawn_post_launch_failed`) and raises `WorkerLaunchedError`, instead of crash-completing the session, which let dispatch revert the row and spawn a second worker. `WorkerLaunchedError.surface_ref` is now optional (`None` for a fire-and-forget process). Recovery for aider and opencode is two steps: stop the process named in the page (`<backend> pid <pid>`), then run `cw spawn close <session-id>`; `cw spawn close` alone does not stop it, and requeueing first starts a second worker on the same worktree. codex is different: its `cw codex run` job completes its own session, so do nothing while the pid is alive and making progress; if it is gone or hung, stop it, then run `cw spawn close`. Limitations: aider and opencode runs without a handle are not auto-harvested and hold their lane slot until the operator acts; a handle-less codex job that dies without completing is not auto-recovered either (the serve-boot orphan pass skips `headless: false` sessions, which is what the codex pre-flight writes); pre-launch failures still count toward the spawn-error backoff and lane breaker (#2593); doctor wedge class 9's `cw spawn close`-only recipe for these sessions is deferred to #2663.

- **Each daemon worker gets its own TMPDIR again, not the worktree that started the supervisor (#2672).** `claude --bg` forwards none of the caller's environment, so the first spawn's TMPDIR (that worktree's `.cw/tmp`) was frozen into the long-lived supervisor and inherited by every later worker; removing that worktree pulled the scratch dir out from under the whole fleet. cw now writes TMPDIR/TMP/TEMP pointing at `<worktree>/.cw/tmp` as an `env` block in the `.claude/settings.local.json` it already writes on every spawn, and the spawn env exports a neutral, worktree-independent `~/.cw/tmp` instead of the spawning worktree's dir. A **supervisor restart is needed** for the neutral value to take effect: the running supervisor keeps its seeded TMPDIR until it is restarted. Workers already running keep their old TMPDIR until they are re-spawned through cw. A worker without the env block (for example one resumed into a worktree whose settings predate this change) falls back to `~/.cw/tmp`, which lives on the home mount, not necessarily the mount the disk-pressure gate probes, and has no retention yet (#2682). New advisory doctor check `worker-tmpdir-scope` flags live cw workers whose effective TMPDIR is outside their own worktree.

- **The codex fix loop's growth guard now also holds the loop to a cumulative budget (#2648).** The per-cycle budget measured each cycle against its own start, so five +12-line cycles (#2590) built an unplanned mechanism without any one cycle tripping it. A cycle that adds net lines now parks `codex_fix_growth_budget_exceeded`, uncommitted, when the net non-test source lines since the loop began exceed `codex_fix_loop_cumulative_growth_budget_lines` (new `orchestrator.yaml` key, default `40`, per originally-found finding, no lane override). Earlier cycles' commits stay on the branch. Behavior change: a loop reaching +41 net lines across cycles (one original finding) now parks where it did not; raise the key, or set `codex_fix_loop_growth_guard_enabled: false` on a lane, to opt out. The check runs only under the growth guard's switch and only when the plan has a `## Files Modified` manifest.

## [1.70.1] - 2026-10-09

### Fixed

- **The opencode executor refreshes `.claude/cw-context.json` on every spawn (#2653).** A reused worktree kept the previous session's context file, so a finalize worker's bare `cw result emit` resolved a stale session id (refused as "already recorded", exit 0) and `check_must_fix_override.py` never saw the operator's `queue_metadata.must_fix_override`; the worker's block was lost and cw synthesized `merge_pending`. `_opencode_preflight` now calls `_write_hook_context` (no Stop hook) with the new session's id and the task's override before any other check. Not addressed here: `cw result emit` still exits 0 on a refusal, git synthesis still produces `merge_pending` with an empty PR url, and there is still no operator command to repair a lost `blocked_reason`.

### Changed

- **CI unit tests run in parallel and drop coverage on macOS.** The unit step uses `pytest -n auto` (new dev dependency `pytest-xdist`), ubuntu measures coverage with `COVERAGE_CORE=sysmon`, and the macOS leg runs without coverage (its output was never consumed). Locally on 4 cores: 8m04s serial → 2m22s.

## [1.70.0] - 2026-10-09

### Changed

- **The operator is the orchestrator session, not a human (ADR-0020).** `cw review settle` now refuses only on positive evidence of a headless dispatch worker (a nearest `.claude/cw-context.json` with `headless: true`, or a `$TMPDIR` inside such a worktree); it no longer refuses an unreadable context file or a linked worktree with no context file, which bounced the settle to a human for no reason. Codex verdict comments, recovery hints, event breadcrumbs, docs, the runbook and the release playbook now address recovery, reaping, `--confirmed-dead` closes, destructive resets (after their evidence checks) and flag arming to the orchestrator session instead of telling a human to run them by hand. Each destructive act names its evidence next to the command (ADR-0020 invariant 3), and headless workers still never force-push or act on a destructive tracker directive. Skill and command behavior changes: orchestrator skills (`/cw-queue-peek`, `/cw-followup`, `/cw-fanout`, `/cw-session-watch`, `/cw-smoke-test`, `/orchestrate-sprint`, `/harden-ticket`) run the recovery they used to hand back; `/queue-issues` starts the dispatch tick, `/post-review` runs `/review` when it has no findings, and `/install-cw` installs missing prerequisites itself; the CLAUDE.md stop-and-ask triggers escalate worker → orchestrator → user. Escalation is worker → orchestrator → human, and a human is reached only for genuine product or scope forks and for gates they opted into (`signoff: operator`, finalize force-hold, `scope_hint: large`); `/review-sweep` keeps its approval gate before posting on someone else's PR. Config defaults are unchanged.
## [1.69.1] - 2026-10-09

### Fixed

- **The opencode executor works with opencode 2.x (#2654).** opencode v2 rejects `--pure` and `--dir` on `opencode run`, so every opencode-executor session blocked as `opencode_no_output`. `build_argv` now omits both (the worker already runs with `cwd=<worktree>`) and passes them only when `opencode run --help` still lists them (opencode 1.x); a failed probe assumes 2.x.
- **A fix-loop row is held until its launched worker is confirmed stopped (#2590, refs #2502).** When the fix agent launched but a later spawn step failed (`WorkerLaunchedError`), the row now records the worker's daemon surface (dev-queue schema 45; older rows load with `fix_dispatch_launched_worker: null`, no data rewrite) and stays RUNNING, keeping its lane slot, until a readable daemon roster no longer lists that surface; only then does the next reconcile tick clear the record and unpark the row for a fresh REVIEW round. Before, an unreadable roster (the leaked-worker sweep found nothing) or a failed stop could let the fresh REVIEW worker overlap the fix worker. If the worker is still unconfirmed 5 minutes after launch, `session.needs_attention` with `paused_status: fix_dispatch_worker_unconfirmed` pages, and it re-pages every 60 minutes (no push notification). Its breadcrumbs name the release: `claude stop <surface_ref>` while the roster lists the worker, or repairing the roster file when it cannot be read (roster unreadable; stopping the worker does not release the row in that case). If `claude stop <surface_ref>` fails or the entry stays in the roster, the entry itself is stale and the operator repairs the roster file as in the unreadable case (fix the corrupt content or remove the stale entry). `cw dev-queue cancel` followed by `requeue --from-cancelled` does not release a held row. There is no force-release flag; a roster that stays unreadable holds the row until it is repaired.

## [1.69.0] - 2026-10-08

### Added

- **The codex fix loop refuses a dirty start, holds a cycle to its plan, and honours the operator's binding constraints (#2633).** A fix cycle now starts only from a clean worktree: unmerged entries, `MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REVERT_HEAD` or any porcelain change parks the cycle as `codex_fix_dirty_start` before the fix invocation runs, and a cycle commits and pushes only the paths it was measured to touch (a staged-set mismatch parks as `codex_fix_scope_drift`). When the plan has a `## Files Modified` manifest, an in-file growth guard parks a cycle that adds a lock, state file, path constant, more than 3 top-level definitions, or more net lines than `codex_fix_loop_growth_budget_lines` (default 40 per open finding) as `codex_fix_growth_budget_exceeded`. The newest operator `auto-dev-preflight-resolutions` comment is rendered into the fix prompt, and a cycle that introduces something it rules out in non-test source parks as `codex_fix_constraint_violation`. A commit hook that rejects a fix commit parks as `codex_fix_hook_failed` with the hook id, exit code and capped, redacted output (name and exit code only for secret scanners); the full output stays in `.cw/codex_driver.log`. New config: `codex_fix_loop_growth_guard_enabled` (default true) and `codex_fix_loop_stall_cycles` (default 1), both with a lane override in `clients.yaml`, and `codex_fix_loop_growth_budget_lines` in `orchestrator.yaml`. The four new reasons and `codex_fix_scope_violation` are registered in `KNOWN_BLOCKER_REASONS`. See `config/CONFIG_REFERENCE.md`, "Codex Fix-Loop Guards (#2633)".

### Changed

- **The phantom and terminal-backstop worktree dirty checks no longer run `git` under `sessions_lock` (#2548).** Before reverting a RUNNING row, the phantom sweep and the TIMED_OUT/COMPLETED backstops checked the session's worktree for unsaved work (`git branch --show-current`, `git status --porcelain` and the unpushed-commit ladder) inside the lock. `reconcile()` now runs those checks before taking the lock, backstop sessions with a RUNNING row first and then the crash-tail phantoms (found with one extra `claude agents --json` call, made only when a live daemon session has a worktree), at most 12 checks per tick within a 30 s budget, and the sweeps only read the results under the lock. A session with no usable result (not captured, capped, budget spent, older than 90 s, or captured at another worktree path) is left exactly as it was for that tick, with one `dirty_check_unavailable` warning naming the session (logger `cw.reconcile.dirty_checks`): its row stays RUNNING and bound, nothing is paged or pushed, and the next tick retries. Only a completed check that found unsaved work parks a row, as before. The backstops now act only on sessions whose row was RUNNING when they read the queue. The same capture runs for every `reconcile()` caller (`cw status`, `cw list`, `cw start`, `cw doctor` and the dispatch loop). `cw.reconcile.phantom._detect` and `cw.reconcile.tasks` leave the lock-invariant allowlist; removing them exposed the salvaged-sentinel scope verification's in-lock `git` (#2641), now allowlisted under `cw.reconcile._shared._sentinels`.
- **`cw spawn close` and `cw spawn complete --force` no longer run the daemon stop under `sessions_lock` (#2547).** The surface stop (a `claude stop` subprocess of up to 10s) now runs after the lock releases, on the already-COMPLETED repeat-close path, the live close path and the `--force` no-op path alike, matching `cw done` and the Stop hook. `cw spawn close` now cancels the task and stamps the session COMPLETED before the stop (previously the stop came first), so a stop failure no longer leaves the session un-stamped; a repeat `cw spawn close` retries just the stop.

### Fixed

- **The codex fix loop no longer mistakes a staged merge for the cycle's own edits, and stops a diverging loop after one stalled cycle (#2633).** A fix cycle is now measured against the tree it started from, so main's changes staged by a merge can no longer read as a cycle edit (and an unfinished merge is refused rather than committed as a merge commit). `codex_fix_loop_stall_cycles` defaults to 1 (was a fixed 2); a lane can set 2 to keep the old tolerance. `fix_loop_diverging` and the `review.fix_loop_divergence_detected` event now list the findings the loop itself generated (new `loop_generated_findings` payload key).
- **Haiku 5.5 workers now get `--permission-mode auto` instead of falling back to `bypassPermissions` (#2624).** `claude-haiku-5-5` (and dated or suffixed ids such as `claude-haiku-5-5-20260101`) is added to the auto-capable prefix allowlist in `cw.native_daemon`, per the Claude Code permission-modes docs. Haiku 4.5 remains non-auto-capable. `config/CONFIG_REFERENCE.md` and `config/clients.example.yaml` now recommend `claude-haiku-5-5` for the finalize stage, and the Haiku note in the reference describes only pre-5.5 Haiku.
- **A classifier-denied auto-merge arm is now reported distinctly (#2625).** When the auto-mode permission classifier denies the `prep_pr_finalize.py arm-automerge` Bash call, the script never starts and the call has no exit status; finalize now emits variant (d) of `automerge_not_armed` (the denial quoted verbatim, the head-pinned by-hand command, and an operator-only allow-rule hint) instead of a generic or misleading `automerge_not_armed`, and `auto-dev.md`'s Tool-Use Denial Exit carves this one call out. Caveat: the ticket's first acceptance clause ("ends with auto-merge armed") is met only for arms the classifier permits; a classifier denial is a human-opened gate, and a cw-side re-arm is deferred to a follow-up (#2638) that needs an operator decision. No change to retry, `pr.auto_merge: false` (#2046) or the fail-closed reader (#2581).
- **`cw dev-queue approve` and `cw dev-queue requeue` now close a leftover routed-result session so it no longer wedges the ticket's worktree (#2517).** A Stop that routed its result while background work was still running (#2458) leaves the session ACTIVE; after `approve` or `requeue` cleared the row's `session_id`, nothing closed it, so dispatch deferred the ticket as `worktree_occupied` indefinitely. `approve` (plain and `--scope-drift`) now closes such a session after the approval and `requeue` before the requeue (after pre-checking it), stopping the worker and flipping the session COMPLETED only once the worker is confirmed gone from the daemon roster; a session absent from a readable roster is closed by the status flip alone (once a second roster read agrees). If the stop does not take, or the roster is unreadable after it, the command exits non-zero naming `claude stop <id>` and `cw spawn close --confirmed-dead <id>` (a requeue leaves the row as it was; an approve has already released the row, so do not re-run it). A session an occupied row still binds, or whose background work is still draining, is left running and named on stderr (a draining session refuses a requeue). This meets the ticket's acceptance line ("after `approve` on a parked ticket, the next dispatch tick claims it without a manual `cw spawn close`") for the CLI; the boundary is the command, not the typist, so an agent or orchestrator session that runs `approve` or `requeue` closes a marker orphan exactly as an explicit operator command would. The unattended callers (auto-adopt gate recipe, `drain`, `auto_fix_ci`) close nothing and stay covered by the #2524 stranded-session page and the `wedge/active-routed-result-stranded` doctor class.

## [1.68.1] - 2026-10-07

### Changed

- review_monitor.py is now a thin entry point over the `review_monitor_lib/` package; CLI unchanged. Re-run scripts/install-skills.sh to link the package and clear `cw doctor` drift warnings; the entry point works without it.

### Fixed

- **Operator commands no longer hang behind a held dev_queue, clients or concurrency_override lock (#2501).** `cw dev-queue add|move|remove|cancel|clear|prune|requeue|approve|revoke-plan-approval`, `cw dev-queue unblock`, `cw spawn complete`, `cw lane add|rm|pause|resume`, `cw config concurrency set|clear` and `cw init` now take those locks bounded, as #2491 did for the sessions lock: each bounded lock waits up to 60s per bounded lock (`CW_SESSIONS_LOCK_TIMEOUT_S`, a historic name that now governs every bounded lock) and then exits non-zero with an error that names the lock and how to find its holder (the new `LockTimeoutError`; `SessionsLockTimeoutError` is now its subclass). `cw spawn complete`, `cw dev-queue unblock` and `cw lane rm` take two bounded locks, so they can wait up to 120s in total and hold the outer lock while they wait on the inner one; the error reports the wait of the lock that timed out. The `cw dev-queue serve` and `dispatch.tick` advice appears only for the sessions and dev_queue locks. A multi-ticket `add`, `remove` or `cancel` stops at the first timeout and prints which tickets completed and which remain: re-running the full `add` or `cancel` command is safe, but `remove` is not idempotent, so re-run it for the not-removed tickets only. `cw dev-queue revoke-plan-approval` is also run by the headless plan-stage worker, which now exits blocked on a timeout instead of hanging. The default is unchanged: commit-after-side-effect callers (`cw spawn close`'s queue write, `cw spawn close --requeue`, `cw dev-queue drain`, the doctor reap paths), dispatch, reconcile and executors still wait. The LEAF locks (events inbox, session inbox) and `dispatch_state_lock` stay unbounded by design, since no operator command meets them behind a wedged holder.

## [1.68.0] - 2026-10-07

### Added

- **`TicketTask.claimed_at` and the `task.session_adopted` event (#2591).** The claim now records its own instant on the row (dev-queue schema 44; older rows load with `claimed_at: null`, no data rewrite). `task.session_adopted` is an audit event, one per row reconcile adopts (see Fixed), carrying `client`, `ticket_id`, `lane`, `session_id`, `session_name`, `attempt` and `claimed_at`. It is not in the default operator-forward set and fires no push notification.

### Changed

- **The gate recipes' plan-of-record read no longer runs `gh` or `git` under `sessions_lock` (#2545).** The `auto_adopt_clean_plan` recipe read each candidate's plan of record (`gh issue view` and `gh api user`, plus `git branch --show-current` for the `.cw/plan.md` fallback) inside the lock. `reconcile()` now reads it before taking the lock, for only the rows the in-lock recipe would act on, and the recipe only looks the result up under the lock, with no subprocess. The pre-pass reads at most 5 plans per tick within a 30 s budget, and a result older than 120 s is not used. A candidate with no usable result (capped, missing, captured for a different session or plan draft, or stale) stays parked and is retried next tick. The same capture runs for every `reconcile()` caller (`cw status`, `cw list`, `cw start`, `cw doctor` and the dispatch loop). `cw.reconcile.gate_recipes` stays off the lock-invariant allowlist.
- **The review recipes' repo-slug check no longer runs `git` under `sessions_lock` (#2564).** The `address_review` and `auto_fix_ci` cross-repo guard ran `git remote get-url origin` from their act phases inside the lock. `reconcile()` now resolves each candidate's worktree or client-workspace origin slug before taking the lock (within a 30 s budget, with one warning when it runs out) and the act phases only read it. A candidate that was not pre-resolved is skipped for the tick with no event and no latch burn, and retried next tick; an unresolvable remote still fails open. `cw.pr_hydrate` leaves the lock-invariant allowlist.
- **The local (aider) harvest no longer runs `git` under `sessions_lock` (#2565).** Harvesting a dead aider session ran up to four `git` calls (`rev-parse`, `merge-base`, `log`, `diff --numstat`) inside the lock, with no timeout. `reconcile()` now collects those git facts for each dead aider session before taking the lock, as its last pre-pass (within a 60 s budget, each git call bounded at 10 s), and the harvest only reads them under the lock, with no subprocess. Facts that are missing, older than 180 s, or captured for a different worktree, default branch or process leave the session untouched for that tick, with one `harvest_facts_unavailable` warning naming the session and ticket, and the next tick retries. A git call that times out during the capture does the same, with a `harvest_git_timeout` warning: a timeout never parks a row and emits no event. A captured git error (`CalledProcessError` or `OSError`) still parks the row `unexpected_error`, as before. The aider.log read and the diagnostics bundle still happen when the result is built. The per-backend synthesis code moves from `cw.reconcile.local` to `cw.reconcile.harvest_synthesis` and keeps logging as `cw.reconcile.local`. `cw.local_runner` leaves the lock-invariant allowlist.
- **The Stop hook's headless scope verification no longer runs `git` under `sessions_lock` (#2566).** `cw signal-stop` now parses the transcript sentinel and measures its scope against git (`merge-base`, `diff --numstat`) before taking the lock; the locked section only reads state, revalidates and writes. A sentinel that lands after the pre-lock parse is picked up by the next Stop, so the late-sentinel deferral window now includes lock wait (it relies on ADR-0003 deferral and reconcile salvage); if the lockless session snapshot cannot be read the sentinel is still harvested, with its self-reported scope uncorrected. `cw.cli.stop_hook.locked` leaves the lock-invariant allowlist.

### Fixed

- **Reconcile now adopts a RUNNING row whose dev-queue stamp failed after its worker launched (refs #2591).** Since #2502 such a row stays RUNNING with no `session_id`, so no completion could ever route to it. Each reconcile tick now binds it to its recorded session when the worktree's `cw-context.json` names the row's client, ticket and current attempt, that session is recorded for the same client and ticket and owned by no other row, and it did not start before the row's `claimed_at`. The bind writes what dispatch's own stamp writes, runs no git, and reverts, stops or parks nothing, so it is not gated by `reap_policy`. Anything short of that proof leaves the row untouched. Until a row is adopted, release it by hand with `cw dev-queue cancel <ticket> -c <client>` and then `cw dev-queue requeue <ticket> -c <client> --from-cancelled` (plain `cw dev-queue requeue` refuses a RUNNING row). Not covered yet: nothing recovers the row when the `sessions.json` write failed, a live worker with no recorded session is still stopped by the leaked-worker sweep and never adopted, and a row bound to an absent session or one that cannot be tied raises no signal; the #2591 follow-up covers those.

## [1.67.3] - 2026-10-07

### Changed

- **The codex orphan clean check no longer runs `git` under `sessions_lock` (#2563).** The reconcile tick's live-writer re-park sweep, the local harvest sweep's codex branch and `cw codex migrate-legacy` ran `git status --porcelain` and `git rev-parse` per candidate inside the lock. `reconcile()` and the legacy recovery now capture both results per candidate before taking the lock (within a 60 s budget) and only read them under it, with no subprocess. A candidate with no probe, a probe for a changed worktree or baseline, or one older than 120 s is left untouched and retried next tick (the legacy recovery reports it unresolved as `clean_probe_unavailable`); a matching clean probe is also deferred because it cannot safely authorize a requeue without a final worktree check, while a probe that captured a git error still parks as `git_error`. The serve-boot pass is unchanged. `cw.reconcile.codex_boot` leaves the lock-invariant allowlist. `CodexHarvestOutcome` gains `PROBE_UNAVAILABLE`.

## [1.67.2] - 2026-10-07

### Fixed

- **A worker launched before a later spawn step failed is no longer reverted to PENDING or spawned a second time (#2502).** A failure in `spawn_create_impl` after `daemon.spawn_bg` returned (the transcript lookup, the parent lookup, the `sessions.json` write) propagated as a plain error, and dispatch's broad spawn-failure handler reverted the row to PENDING with the spawn-error backoff and a lane circuit-breaker count, so a later tick spawned a second worker for the ticket. A failure after `executor.spawn` returned (the dev-queue stamp, the `session.spawned` event, the console line) took the same path. `spawn_create_impl` now raises the new `WorkerLaunchedError` (a `CwError` carrying `session_id` and `surface_ref`) for those failures. Dispatch keeps the row RUNNING, retries the stamp once, charges no backoff and no breaker count, and pages `session.needs_attention` with `paused_status: spawn_post_launch_failed` (once per failure, no push notification). The `fix_dispatch` and `address_review` guards record the launched session and page instead of reporting a failed spawn. When the `sessions.json` write is what failed, the worker is recorded and paged, not kept running: the leaked-worker sweep stops it on the next reconcile tick, and the row stays RUNNING bound to a session id that `sessions.json` does not have (a fix-loop handoff is instead unparked for a fresh REVIEW round). Not covered: only failures after a worker exists are exempt from the backoff and the breaker; pre-launch local errors and `SpawnUnregisteredError` keep today's revert, backoff and breaker count (#2593). Only the claude-native executor path is covered; codex, opencode and aider workers started through `_spawn_fire_and_forget` can still be duplicated (#2592). Nothing recovers a RUNNING row whose `session_id` is missing or names an unrecorded session automatically (#2591), and a fix-loop worker can overlap the fresh REVIEW round when the roster is unreadable or its stop fails (#2590).
## [1.67.1] - 2026-10-06

### Fixed

- **The idle, stalled and phantom sweeps now page once when the staged-advance guard refuses a session's result on a stage mismatch (#2513).** Each sweep latched the refusal silently, so the worker's real result (e.g. a `blocked` finalize sentinel) was dropped with no page. They now emit one `session.needs_attention` with the canonical 9 fields before the existing latch, as the local dead-process harvest does since #2490, and stamp the latch only once that write succeeded, so a failed write is re-paged next tick. The phantom sweep (worker gone from the daemon roster) uses `paused_status=sentinel_stage_mismatch_dead_session` and the recovery command `cw spawn close --confirmed-dead --requeue <id>`. The idle and stalled sweeps (worker still in the roster) use a new `paused_status=sentinel_stage_mismatch_live_session` whose breadcrumbs say the worker may yet report a result and give `cw spawn close --requeue <id>`, never `--confirmed-dead`. A non-stage refusal (e.g. a PENDING row still carrying the session id) is latched silently as before, and a session latched before the upgrade is never re-offered or paged. Nothing is closed, requeued or reaped automatically, no push notification fires, and phantom's `sentinel_mismatch_veto_cap_exhausted` escalation is unchanged. The page, payload and emit move from `cw.reconcile.local` into `cw.reconcile._shared` (`stage_refusal_page`, `emit_stage_refusal_pages`, `page_and_latch_stage_refusal`), together with `SENTINEL_STAGE_MISMATCH_DEAD_SESSION_REASON`; the local harvest's page text is byte-identical. `attention_watch.py` shows the new status's breadcrumbs.
- **`cw doctor --reap` now reports a bounded sessions-lock timeout instead of aborting (#2504).** A `SessionsLockTimeoutError` during the per-session reaps or the stranded routed-result close used to escape as a bare exception after the queue revert was already saved, skipping the remaining reaps, the leaked-worker sweep and the rest of the report. The timeout is now caught: the reap stops at the first timeout, the lock-free leaked-worker sweep still runs, and a failing `wedge-reap` check (text and `--json`, exit 1) lists what was reaped, what was not, and what to re-run. A clean reap is unchanged and silent.
- **`--repo-path` is now normalized to the git toplevel for `arm-automerge` and `check-automerge-allowed` (#2581).** A path pointing at a subdirectory was passed through as given, so the config lookup missed `.claude/project-config.yaml` and gh ran from the subdirectory. The path is now resolved with `git rev-parse --show-toplevel`; a path that is not a directory or not inside a git work tree exits 2 (`ERROR: --repo-path is not inside a git work tree: <path>`) instead of silently skipping the config lookup. Omitting `--repo-path` is unchanged.
- **`/review-monitor` re-arm and `cw-session-watch` PR-open recovery no longer print "disabled via config" on an exit 2 (#2585).** Both gated a bare `gh pr merge --auto` on `check-automerge-allowed` and printed the `pr.auto_merge: false` opt-out message on any non-zero exit, including exit 2 (`pr.auto_merge` undeterminable, #2581). They now arm through `prep_pr_finalize.py arm-automerge` (bounded retry, read-back, `--head-sha` pin) and branch on its exit status: only exit 3 claims the opt-out, exit 1 reports the arm failure, and any other exit prints that arm-automerge refused with the reason on stderr and the PR left unarmed.

### Changed

- **`check-automerge-allowed` and `arm-automerge` now fail closed on a config they cannot read, and `arm-automerge` pins the arm to the verified head SHA (#2581).** An existing `.claude/project-config.yaml` that could not be parsed (invalid YAML, a non-mapping root or `pr`, a non-bool `pr.auto_merge` such as the string `"false"`, unreadable or non-UTF-8 bytes, or PyYAML missing from the interpreter running the script) was treated as "arming allowed", so it could defeat `pr.auto_merge: false` (#2046). The shared gate (`read_automerge_gate`) now refuses: both subcommands exit 2 with `ERROR: cannot determine pr.auto_merge (<reason>); refusing to arm auto-merge (fail closed, #2046/#2581)`; `check-automerge-allowed` also prints `false`, and `arm-automerge` makes no gh call. Without PyYAML a dependency-free line scan still reads the canonical `pr:` / `auto_merge: true|false` shape, and a file that never mentions `auto_merge` stays allowed; no config file is still allowed, and exit 3 and exit 1 stay reserved for an explicit `false`. `verify` is unchanged and never downgrades `--require-automerge` on an unreadable config. `arm-automerge` now requires `--head-sha <40-hex>` (the verified local HEAD) and passes `--match-head-commit` to `gh pr merge --auto --squash`, tying the arm to the verified SHA at arm time (closing the verify-to-arm window); a mismatch fails the arm with gh's stderr in `gh_stderr` and the existing exit-1 BLOCK. The pin applies only to arms the call issues; an already-armed PR is still a no-op success. `/ship-it` Step 4 and `/auto-dev-finalize` Steps 4c and 4d pass `--head-sha`.

## [1.67.0] - 2026-10-06

### Fixed

- **Finalize now arms auto-merge through `prep_pr_finalize.py arm-automerge`, and `automerge_not_armed` carries gh's stderr (#2576).** `/ship-it` Step 4 and `/auto-dev-finalize` Step 4d ran one bare `gh pr merge --auto --squash` with no retry and no stderr capture, and the `automerge_not_armed` blocker named only the failed verify check. The new subcommand retries up to 4 times with linear 3s/6s/9s backoff, reads `autoMergeRequest` back through `gh pr view` instead of trusting gh's exit code (a non-null `autoMergeRequest` or a `MERGED` state counts as success even after a non-zero exit, so re-running it is idempotent), and puts gh's last stderr in its JSON result and in `blocker.details`. It re-checks `pr.auto_merge` itself and, when it is `false`, makes no gh call and exits 3, which callers treat as leave-open (#2046). Step 4c's headless re-verification now re-arms once, only when `automerge-enabled` is the sole failed check, before emitting the sentinel; the finalize call sites probe the repo copy of the script first and report a stale copy (argparse exit 2) as an invocation error, not a gh failure. Retry plus read-back covers transient failures; the cause of the original failure is not established, and the captured stderr is there so a future occurrence can be diagnosed.
- **A legacy local liveness handle no longer lets an opencode session be harvested as aider, and a harvest exception no longer stamps `stage2_impl` on a non-IMPL row (#2512).** A `local_liveness` handle written before the `backend` field existed (#2369) migrates to an explicit `"aider"`, byte-identical to a genuine aider handle, so a pre-upgrade opencode run was harvested by git synthesis and stamped `stage2_impl`, which the stage guard then refused. A recorded `"aider"` is now verified at harvest against the worktree's launch logs: only `.cw/opencode.log` harvests through the opencode path (with a one-line warning); only `.cw/aider.log` keeps git synthesis; with both or neither the spawn stage decides, IMPL keeping git synthesis and any other stage parking the row BLOCKED_ON_USER with an `unexpected_error` result at the row's own entry marker instead of guessing. The exception fallback now stages at the row's entry marker and logs the exception, and `local_runner.make_blocked` nulls `scope.lines_actual` for `stage1_plan` and `stage1_pre_flight` so its scope is valid for every marker. The state schema is not bumped, no persisted record is rewritten and there is no new `cw doctor` check. Not covered: a misconfigured `backend: local` on a non-IMPL stage still harvests through git synthesis and is refused and paged by the stage guard (as before); the idle, phantom and stalled sweeps (#2513) and liveness paging (#2153) are unchanged.

### Changed

- **The liveness dead-session page fires once per death, not once an hour (#2153).** A session latched at the top staleness bucket used to re-send `session.needs_attention` and a push every `liveness_attention_renotify_interval_minutes`. That knob is now a re-evaluation cadence: the page fires again only when its evidence key changes (the reason, the last content-bearing transcript timestamp, or the owned queue row's status), and `Session.liveness_attention_evidence_key` holds the key, with no schema bump. The page's breadcrumb keeps its text and appends "evidence suggests this session is dead (confirm before closing)", the last transcript record (with an `API Error` snippet), the flat hours, and the remedy `cw spawn close --confirmed-dead <id>` then `cw dev-queue requeue <ticket> -c <client> --from-cancelled`. Six additive payload keys carry the same: `last_record_type`, `last_record_ts`, `last_record_is_error`, `close_command`, `requeue_command`, `evidence_key`. `cw doctor`'s `wedge/active-daemon-stale-no-sentinel` recipe carries the same suffix, and `cw dev-queue tasks` shows `dead_session_paged` in the ATTENTION column for a row whose session holds a page. Nothing closes, requeues or reaps automatically. `cw.reconcile.routed_result_sessions.stranded_close_command` is replaced by `cw.reconcile.liveness_page.close_command`.

## [1.66.0] - 2026-10-06

### Added

- **Every state-file lock now refuses a same-thread re-entry, and lock order is checked (#1233).** A new guard, `cw._lock_guard.lock_guard`, wraps the ten state-file lock context managers: `sessions_lock`, the dev-queue and plan locks, `concurrency_override_lock`, `clients_lock`, `dispatch_state_lock`, the focus lock, and the event inbox, session inbox and history locks. It keeps a per-thread stack of held locks and checks it before any `open()` or `flock()` syscall. Re-entering a lock the thread already holds raises `CwLockReentrancyError` instead of hanging forever in `flock()`; before this only `sessions_lock` had that check. Locks are ranked `SESSIONS` < `STATE` < `LEAF`: taking a lower rank while a higher one is held, or anything while a leaf (inbox or history) lock is held, raises `CwLockOrderError` when `CW_LOCK_DEBUG=1` and otherwise logs one WARNING per violating acquisition on logger `cw._lock_guard` and proceeds. Another thread waiting on the same lock is not a re-entry and still blocks. Five lock context managers stay unguarded by design (`dispatch_loop_lock`, `_hook_context._context_lock`, `_audit_outbox_lock`, `codex_legacy_marker_lock`, `_resume_trigger_lock`), and an AST test fails when a new `flock` context manager is neither guarded nor listed with a reason.
- **ADR-0019 records the lock discipline (#1233).** It sets the rank table (generalizing ADR-0005's `state_lock` → `dev_queue_lock` order), re-entry as an error, no subprocess under `sessions_lock` except the ticket-tracked sites (#2545-#2551, #2557, #2563-#2566), and one inbox-emit rule: emitting inline under `dev_queue_lock` is allowed, the inbox lock is a strict leaf, and emitting after release is a choice, not a deadlock fix. The lock-order prose in the code now cites it instead of three contradicting versions. ARCHITECTURE.md gains §7/§8 #14, and the ADR index now lists ADR-0005 as Accepted, matching its own status line.
- **A suite-wide test harness enforces the lock discipline (#1233).** An autouse fixture records every guarded lock event and every real subprocess launched under `sessions_lock` from `cw` code, and fails the test at teardown on a re-entry, an order violation, an in-lock subprocess outside `SUBPROCESS_UNDER_SESSIONS_ALLOWLIST` (each entry names its follow-up ticket), or a lock still held on any thread. It asserts from the recording, so a re-entry swallowed by `except CwError` still fails. A test that violates the discipline on purpose opts out with `@pytest.mark.lock_violations_expected("reentry" | "order" | "subprocess")`; a leaked lock cannot be opted out of. Known limit: a test that mocks `subprocess.run` or `Popen` is not checked for in-lock subprocesses. Its first full-suite probe found four untracked in-lock subprocess sites, filed as #2563-#2566.

### Changed

- **`SessionsLockReentryError` is renamed `CwLockReentrancyError` and now covers every guarded lock (#1233).** It is still a `CwError`, so existing `except CwError` handlers are unaffected, and it now carries `lock_name`, `path` and `held` (the thread's held lock names, outermost first). There is no alias for the old name. `cw.config._sessions_lock_state` is removed; `cw._lock_guard.held_locks()` and `is_rank_held()` report the calling thread's held locks.
- **The cli transcript sentinel scan and the reconcile sentinel scan now take the last real block inside one transcript block (#2515, #2490).** `_parse_sentinel_from_transcript` and reconcile's `_parse_sentinel_from_blocks` extracted one block per text, skipped placeholders, and handed the whole text to `parse_stdout`, so a text or `tool_result` block holding two result blocks collapsed to `BlockedResult(multiple_result_blocks)`. Both now delegate to a new `parse_last_block_per_chunk` in `cw.auto_dev_result`, which runs `parse_last_block` on each chunk and keeps the last non-None result: the last real block in a chunk wins, and an earlier or later placeholder, documented example or valid block in the same chunk no longer hides it. Behavior change: a reconcile salvage chunk that used to collapse to `multiple_result_blocks` (and be requeued under the attempt cap) can now salvage its last real block as a terminal result, reaching `_salvage_terminal_result`, the phantom and idle detectors and the usage-limit mid-turn path. Unchanged: an unusable last block is still the final word, a truncated frame still reads as no sentinel, and a frame split across records is not joined. `parse_last_block` and its internal block parser gain an optional `warned_blocks` set; the dedupe key is now per block payload instead of per whole text. Both scans now filter on the task's ticket identity, so a chunk quoting a sibling ticket's blocks is skipped rather than collapsing to `multiple_result_blocks` or being salvaged: reconcile's `_parse_sentinel_from_blocks` takes an optional `ticket_id` and reconcile passes the session's own; `_parse_sentinel_from_transcript` takes an optional `ticket_id` too, otherwise reads it from the worktree's `cw-context.json`, and fails closed (returns `None`) when no identity is available or an explicit one disagrees with the context's.

### Fixed

- **A DAEMON session with no surface, Claude session id, transcript or local liveness handle no longer reads as live forever, and `cw queue peek` no longer reports an earlier stage's result as its verdict (#2417).** The liveness sweep skipped such a session indefinitely, so it stayed `live` and held its lane slot until the queue's age limit. It is now aged from `started_at` through the existing ladder (REVIEW's 15-minute floor is the grace period; `ORCHESTRATE` sessions and sessions with a local process handle are excluded), emitting `session.liveness_changed` and, at the top bucket, `session.needs_attention` with the existing `session_unresponsive` reason and a `session age ...` breadcrumb. Both events gain an additive `staleness_source` field (`transcript` or `session_age`). This is signal-only: nothing is stopped, requeued or reaped. In a reused worktree, `cw queue peek` fell back to the newest JSONL there and showed the previous stage's `stage_complete` sentinel for the current session. For a session whose row has both Claude ids null, peek now skips that fallback, the ticket-name heuristic and the idle-age scan, and shows a `PEEK-BLIND` row reading `blind — never started` (or `blind — no Claude transcript (local process handle present)` when a local handle exists). Exact-id and surface matches, OpenCode logs, and tasks with no Session row behave as before.
- **`cw review check-voided --voided-findings-out` no longer leaves a stale record behind when there is nothing to record (#2532).** When the merged record rendered empty the command wrote no file but also left whatever an earlier run had written at that path, so `/auto-dev-review` step 5 could post an outdated `## Voided Review Findings` comment as current. The empty-render case now removes any file at the path, on both the success path and the refused exit for an unmatched new entry (#2319); a missing file or parent directory is not an error and no directory is created. `--deferred-findings-out` is unchanged because it is cumulative across rounds. A run that fails before the write (for example a malformed payload) still leaves the existing file untouched. The `--voided-findings-out` help text and step 5 of `/auto-dev-review` now describe the removal.
- **The idle sweep now completes a session whose `BlockedResult` landed the dev-queue row terminal-FAILED, and stops its daemon surface (#2482).** When the emitted or transcript-derived result was a `BlockedResult` that the attempt-cap catch-all landed terminal-FAILED, the idle sweep treated it like a stage-mismatch refusal: it stamped the `sentinel_stage_mismatch_refused` marker and left the session ACTIVE with its worker still running. It now completes the session as NORMAL, the same way it already did when the row was raced terminal (#2140), and emits `SESSION_COMPLETED`; the native daemon surface is stopped through the deferred post-lock path, so no daemon call runs under `sessions_lock`. This mirrors the Stop hook's handling of the same outcome (#1273, #2458), except the Stop hook stops directly and leaves the session ACTIVE. A real stage-mismatch refusal still stamps the marker and does not stop the worker.

## [1.65.0] - 2026-10-06

### Added

- **`cw doctor` now reports the effective codex fix-loop state per codex review lane with a new `codex-fix-loop/<client>/<lane>` check (#2542).** Nothing showed an operator whether the `--sandbox workspace-write` fix loop was on for a lane, or whether the value came from the lane's `codex_fix_loop_enabled` or the global `default_codex_fix_loop_enabled` in `orchestrator.yaml`. The check lists only lanes whose review executor is codex, resolves the state through the runtime's own resolver so it cannot drift, and names the source (`lane` or `global default`) and the key to change. It is advisory (`ok=True`, `warn=True` only when the loop is on, so doctor's exit code is unchanged) and read-only: an absent `orchestrator.yaml` is not created, and a load failure prints a fixed message with the exception class name only.

### Changed

- **Reconcile's daemon stops and GitHub calls now run after `sessions_lock` releases (#1232).** `reconcile()` always builds one post-lock job sink (`cw.reconcile.deferred`: `DeferredReconcileJobs`, `PostLockJob`, `defer_surface_stop`, `run_post_lock_jobs`) and drains it from its `finally`, stops first and review dispatch second. The surface stops in the phantom, idle, stalled and routed-sentinel completion paths, and the leaked-worker sweep's stops, are queued in-lock after the session is stamped terminal and saved, then run lock-free; the phantom paths now emit `SESSION_COMPLETED` before the stop instead of after. The reviewer request (`add_pr_reviewer`) and the gate-recipe audit comments (`post_issue_comment`, helpers moved to `cw.reconcile.gate_recipe_comments`) are queued the same way. Each job runs isolated: an `Exception` is logged as `post_lock_job_failed label=...` and the remaining jobs still run. The usage-limit mid-turn stop stays in-lock (#2549), and a new AST guard pins every `.stop(` call under `cw.reconcile` to an allowlist. Outside reconcile, `cw orchestrate retire` runs the `review_monitor.py complete` cleanup before the lock, so no subprocess runs while it holds `sessions_lock`. `cw done --cleanup` is unchanged: it still removes the worktree inside `sessions_lock`, because validation, removal and the completion stamp must be serialized; a lock-free version is tracked in #2557. Known limit: the reviewer-request latch and the gate-recipe approve/adopt transition are committed in-lock, so a reviewer request or audit comment lost before the drain (for example, a crash) is not replayed; a lost stop is recovered by the next tick's leaked-worker sweep.
- **Patch coverage now sees `.claude/scripts`, and each source tree has its own coverage floor (#2249).** The unit run measured only `--cov=cw`, so `coverage.xml` held no `.claude/scripts` classes and the `diff-cover` patch gate (CLAUDE.md gate 12) passed by vacuum on any diff confined to those worker-loaded scripts. CI's unit step, the pre-push `diff-cover` hook and CLAUDE.md gate 10 now also pass `--cov=.claude/scripts`; the `diff-cover` invocation is unchanged. The blended `--cov-fail-under=88` is removed, because measuring the scripts tree (about 52%) would have let `src/cw` (about 99%) fall roughly six points unnoticed. A new CI step, `Coverage floors (per source tree)`, runs right after the unit step on both OS legs and enforces `src/cw` at 88% (unchanged) and `.claude/scripts` at 50% with `coverage report --include=<tree> --fail-under=<floor>`. The whole scripts tree counts, with no omit list, so scripts tested only through a subprocess count as uncovered. Ratchet: when a PR lifts script coverage, it raises the scripts floor to floor(measured) − 2 in `ci.yml` and CLAUDE.md together; the floor is never lowered to land a change. Behavior change: a PR that adds or edits an uncovered line under `.claude/scripts` now fails the patch-coverage gate.
- **A lane can now set `codex_fix_loop_enabled: false` to opt out of a globally enabled `default_codex_fix_loop_enabled` (#2541).** `LaneConfig.codex_fix_loop_enabled` was `Literal[True] | None`, so a lane could only opt in and `false` failed validation at config load. It is now `bool | None` and resolves as the explicit lane value first, with `null` (or unset) deferring to the global default. With `false`, no `--sandbox workspace-write` fix pass runs for the lane and a blocking cycle-0 review parks on `CODEX_MUST_FIX_FINDINGS`. Existing configs are unchanged. An end-to-end test covers the zero-write guarantee. Behavior change for the reap and orphan gates in `codex_boot` and `local`: they follow the same resolver, so an opted-out lane now counts as fix-loop-off there.

### Fixed

- **An `orchestrator.yaml` or `clients.yaml` that is not valid UTF-8 no longer aborts `cw doctor` (#2554).** Both loaders read the file with a bare `read_text()`, so undecodable bytes escaped as a `UnicodeDecodeError` traceback and `cw doctor` produced no report. Both loaders now read explicit UTF-8 and raise `ConfigValidationError` with the fixed message `<path>: file is not valid UTF-8`, which never includes file contents or byte values. `cw doctor` reports the failed `orchestrator.yaml` or `clients.yaml` check and completes the remaining checks. Three doctor sites called `load_orchestrator_config()` unguarded and are now guarded: the `timed_out-merged` check is read-only and degrades to default config, while the active-daemon-stale and routed-result wedge detectors skip when the config is unreadable, so `cw doctor --reap` never reaps on default thresholds the operator did not set. The default `orchestrator.yaml` and `clients.yaml` writes are now explicit UTF-8, matching the explicit UTF-8 reads. Side effect: the dispatch loop's guarded config reload now keeps the last-good config for an undecodable file instead of crashing.

## [1.64.0] - 2026-10-05

### Added

- **`cw doctor` now nudges toward `cw session prune` with a new `sessions-size` check (#1999).** `sessions.json` grows without bound, and nothing told an operator when it was worth pruning. The check is an advisory WARN (`ok=True, warn=True`, so doctor's exit code is unchanged) once the file exceeds the new `sessions_size_warn_bytes` field of `orchestrator.yaml` (default 15000000, about 15 MB), and the detail names the field and the `cw session prune` command. It is stat-only and read-only: it never parses or prunes `sessions.json`, and an absent file is healthy. Because `cw session prune` keeps live and dev-queue-referenced sessions, raise the field if the warning persists after a prune. The `_seed_sessions` test helper is also hoisted into `tests/conftest.py`.
- **The `operator.escalation` event payload now carries `trigger: "timer"` (#1680).** The event is emitted solely by the flat 45-minute park timer in `run_escalation_sweep`, never by a worker asking for help, but nothing in the payload said so. The new `trigger` key (constant `ESCALATION_TRIGGER_TIMER`) records why the event fired and `docs/events.md` now states the timer semantics outright. The change is additive: the event name, the 45-minute interval and every existing payload key are unchanged, and no worker-initiated trigger exists yet, so consumers should tolerate additional `trigger` values in future.
- **`dispatch.tick` now carries `last_error` on spawn failures (#1679).** A tick reporting `skip_reason=spawn_error` previously said nothing about why: the failure text reached only `lane.paused`, and only once the lane circuit breaker tripped. The main claim-loop tick now gains an additive `last_error` string whenever a spawn failure occurred that tick (generic spawn exception, non-live hook-context conflict, or the codex capability breaker), collapsed to one line, redacted, and truncated to 500 characters plus `…`. The key is absent on every other tick, and existing consumers are unchanged. Documented under `dispatch.tick` in `docs/events.md`.
- **`cw doctor` now flags a stale optional-extra install with a new `cw-deps-drift` check (#2124).** `cw-deps` only proves that declared dependencies are installed, so a tool environment carrying `mcp` 1.27.1 while `uv.lock` pins 2.1.1 (the mcp 2.x incident) reported healthy. For an editable install, the new check compares the installed version of each package declared in `[project.optional-dependencies]` (`mcp`, `starlette`, `uvicorn`) against the source tree's `uv.lock` and warns with `uv tool install --reinstall -e '<path>[<extras>]'`, listing every extra still in use because the reinstall replaces the tool environment. Only drift warns: an extra whose packages are not installed, a package missing from the lock, a registry install, and an unreadable or malformed `pyproject.toml`/`uv.lock` are skipped with a reason. Only packages named directly in the extras are checked, not their transitive dependencies. `_dep_distribution_name` now also strips an `[extras]` bracket (`mcp[cli]>=2.1.1,<3` resolves to `mcp`).

### Changed

- **Compact age rendering (`Nm`/`Nh`/`Nd`) now lives in one place, `cw._util.format_compact_age` (#2271).** The `board` age column, `cw review dispositions` age cell and the `just now` / `Nm ago` text in `cw list` and `cw status` each carried their own copy of the minute/hour/day threshold ladder and `_SECONDS_PER_*` constants. All three now call the shared helper and keep their own sentinels (`—`, `?`, `unknown`, `just now`). Output is unchanged except one edge case: the board age for an anchor in the future (clock skew) now renders `0m` instead of `-1m`. The TUI's elapsed-time formatter is deliberately not merged: it shows seconds, uses two zero-padded units and never reaches days, so it is a different format rather than a fourth copy.
- **`cw review check-voided` now fails on a `new_voided_entries` entry that matches no accepted finding (#2319).** A mis-copied anchor used to record a void that suppresses nothing and exit 0, so the finding re-appeared on the next pass with no explanation. The command now counts each distinct unmatched new entry in the new additive `verdict.unmatched_voided_count`, prints one stderr warning per anchor, still prints the full `{verdict, adjudications}` JSON, and then exits 1. Only `new_voided_entries` are checked; a prior void in `comment_bodies` that matches nothing is still normal. Matched suppressions and their `review.finding_voided` events are unchanged and fire before the exit. With `--voided-findings-out` the record is written before the exit and, on the refused exit, holds the prior voids plus only the new entries that matched. `--allow-unmatched-voided` keeps exit 0 and the warnings and also records the unmatched entries. `/auto-dev-review` step 5 documents the exit and adds a `voided_unmatched_count: <N>` friction line. Behavior change: an unmatched new entry that previously exited 0 now exits 1.

### Fixed

- **A session left ACTIVE after its result was already routed is now detected, paged once and closable by the operator (#2524).** A #2458 partial route (a Stop with `background_tasks` still pending) routes the session's staged `cw result emit` result, so the ticket's row advances, but leaves the session ACTIVE for a later Stop that may never fire. Nothing completed it afterwards: the idle sweep skips a result once it is marked consumed and the stalled sweep skips `emit_cli` results, so the session held a ceiling slot and its worktree indefinitely while its worker stayed live in the daemon roster. A new reconcile detector matches only a session carrying the `sentinel_partial_route_consumed` marker (latched stage refusals excluded) whose worker is still in the roster, that has a resolvable ticket id, no RUNNING/BLOCKED_ON_USER/AWAITING_OPERATOR_SIGNOFF row bound to it, a transcript in the 30m or 45m liveness bucket for the advanced row's stage, and no background work still draining. Reconcile emits one `session.needs_attention` (`paused_status=routed_result_session_stranded`, breadcrumbs naming `cw spawn close --confirmed-dead <id>`) and a proposal-only `session.reap_proposed` (`proposed_action=close_routed_result_session`, `reason=routed_result_stranded`), latched by `reap_proposed_at`; it fires no desktop push and never closes the session under any `reap_policy`, including `auto` (signal-only, per ADR-0014). `cw doctor` reports the same state as `wedge/active-routed-result-stranded`, and only `cw doctor --reap` closes it: the session is marked COMPLETED (`completed_reason=user`, `reap_reason=routed_result_stranded`) and its worker stopped, with no queue row touched and no `session.completed` emitted. `cw orchestrate run` never authorizes the proposal. `cw dev-queue status`'s `[ORPHAN?]` annotation now names the ceiling-counted sessions no occupied row owns (up to five, with their tickets), and the misleading Stop-hook comments that said the idle sweep completes such a session are corrected. Not included: the Stop hook scheduling its own deferred close, and an automatic close under `reap_policy: auto`, which needs an ADR decision first.
- **The test suite can no longer read or write the operator's real `~/.cw`, `~/.claude` or `~/.config` (#1756, #2460).** Many `src/cw` paths derive from `Path.home()`, some bound at import time (`cw.config`'s state/config dirs, which also read `XDG_*`, `queue_peek.CLAUDE_PROJECTS`, `native_daemon._JOBS_PATH`, the `doctor` seams) and some at call time (`claude_project_dir()`, the hashed `~/.cw/wt/<hash>` worktree base). Only 129 hand-placed `monkeypatch.setenv("HOME", ...)` calls kept tests off the real home, so a test that missed one leaked into it: transcript directories under the real `~/.claude/projects/` (#1736), and a leftover `~/.cw/wt/<hash>/dev-IMPL-NEW-3` that made a later dispatch test refuse the stale worktree and fail (#2460). A new `tests/_session_home.py`, imported by `conftest.py` before any `cw` module, now points `HOME` at a throwaway directory, writes a minimal `.gitconfig` (the `cw test` / `test@example.com` identity) there and drops `XDG_CONFIG_HOME`/`XDG_DATA_HOME`/`XDG_CACHE_HOME`/`XDG_STATE_HOME`. A new autouse `_isolate_home` fixture then gives each test its own `HOME` at `tmp_path / "_home"`. 127 of those per-test `setenv("HOME")` workarounds are deleted; the two that set a HOME with deliberate content stay (`test_worktree_refresh.py`'s submodule git config, `test_codex_executor_integration.py`'s child-process layout). The #1736 leak guard now watches the real home captured before the redirect. Live runs that need real credentials opt the whole process out with `CW_TEST_REAL_HOME=1` or any of the `INTEGRATION_CODEX_LIVE` / `INTEGRATION_OPENCODE_LIVE` / `INTEGRATION_REAL_API` gates; an opted-out run gets no redirect at all, so run those gates against their own live test files, as the nightly workflows do. Test infrastructure only; no `src/` change.
- **`prep_pr_finalize.py verify --require-automerge` now accepts a PR that is already `MERGED` (#2163).** Repos whose ship-it does a synchronous `gh pr merge --squash` (no required status checks) leave the PR merged with `autoMergeRequest` null, which verify previously failed as "auto-merge is not enabled". The `automerge-enabled` check now passes with detail "PR already merged — auto-merge not needed"; the JSON still carries `pr_state: "MERGED"` and `automerge_enabled` stays false, and the Ship Summary prints `Auto-merge: n/a (PR already merged)`. A CLOSED-unmerged PR still fails, and the armed-auto-merge path is unchanged.
- **An `address_review` session now reaches `COMPLETED` instead of staying `ACTIVE` forever, releasing its worktree and host slot (#2031).** The recipe dispatched `/address-review` with `headless=True`, but that skill emits no `AUTO_DEV_RESULT` sentinel and owns no dev-queue row. Since ADR-0014 the Stop hook defers a sentinel-less headless session unconditionally, so the session never completed and `cw worktree gc` reported its worktree `SKIP_LIVE` indefinitely. The dispatch is now non-headless (as `fix_agent` already was): the session completes at the first Stop with no pending background tasks, which drops it from the live-session set `cw worktree gc` consults (the PR-state and clean-tree conditions for removal are unchanged). Dropping `headless` also drops the headless-only guards for these sessions (background-tool and subagent-spawn guards, the `cw review settle` refusal), the same exposure `fix_agent` has. A new AST test pins every `spawn_create_impl` call site's `headless=` value, requiring `headless=True` callers to use an `/auto-dev ... --headless` prompt. The `cw spawn --headless` help no longer promises the removed 30-minute `TIMED_OUT` budget. Sessions already stuck this way are cleared with `cw spawn close --confirmed-dead <id>` or `cw doctor --reap`, then `cw worktree gc`.
- **A failed `session.result_emitted` audit append no longer discards an accepted result (#2465).** The operator chose fail open for #2439 audit failures, but the shipped door raised the event-inbox `OSError` before `save_state`, so direct `cw result emit` and executor-direct writers lost a result that had already won first-writer-wins arbitration (only the Stop-hook wrapper caught it). The audit helper now logs the `OSError` as a missing audit record and the normalized `last_result` is persisted on every path: `cw result emit`, the Stop-hook harvest, executor-direct writes and the reconcile result-write seams. A refused write still mutates nothing and records no event, a failure to persist session state still surfaces as a state-write failure, and the event stays audit-only with no routing or completion effect. The Stop hook's own handler now reports a state read/write failure, since the audit failure no longer reaches it.
- **Headless workers can no longer commit `.claude/cw-context.json` and `.claude/cw-context.json.lock` into a ticket branch (#2447).** Worktree creation excluded only `.cw/` through the repo's `info/exclude`, so in a client or template repo whose own `.gitignore` does not list the dispatch-written context file, an impl worker's blanket `git add` (no command file asks for one; it is ad hoc worker behavior, and the codex fix-loop fence also stages with `git add -A`) picked it up and the PR carried a cw runtime artifact. `_register_cw_exclude` now also registers `.claude/cw-context.json*` (one pattern covering the file and its `.lock`), appending each pattern only if missing so a repo whose exclude file predates this fix is topped up on the next worktree creation. The exclude file is shared by every worktree of the repo; a worktree reused without a new creation picks it up once any new worktree is created for that repo. An exclude never applies to a path git already tracks: in a repo whose base branch tracks `.claude/cw-context.json`, untrack it there with `git rm --cached`.

- **The `address_review` review recipe now actually spawns its `/address-review` session (#1229):** when a PR came back `changes_requested`, the recipe emitted `pr.action_taken` and stamped its once-per-episode latch, but its spawn ran while `reconcile()` still held the sessions lock. The spawn's own lock acquisition raised `SessionsLockReentryError` (#1228), which the recipe swallowed into a `pr.action_failed` event, so no worker ever started and the latch stayed stamped for the episode. `auto_fix_ci`'s immediate "run a dispatch tick now" call failed the same way and fell back to the next independent tick. Both recipes now hand their dispatch to a caller-owned sink that `reconcile()` drains after the sessions lock releases, the same hoist `run_fix_dispatch` got in #2064; the sink is drained from a `finally`, so a job whose one-shot latch is already stamped is still dispatched if a later step of the locked pass raises. A job that fails for any reason (not just a `CwError`) is logged with its traceback and recorded as `pr.action_failed`, and does not stop its sibling jobs or the rest of the post-lock pass. Only the dispatch loop fires these two recipes: operator read commands (`cw status`, `cw list`, `cw start`, `cw doctor`) also call `reconcile()` but no longer run `address_review`/`auto_fix_ci` at all, so they cannot spawn a worker or consume the one-shot latch. `auto_fix_ci` now only requeues the ticket's row and leaves it to the loop's next tick, dropping the nested dispatch tick that could only ever hit the loop's own lock.
- **A held `.sessions.lock` no longer hangs `cw list`, `cw status`, `cw spawn close` and the other operator commands forever (#2491).** `sessions_lock()` blocked indefinitely when `cw dev-queue serve` held the lock, which also blocked the documented dead-session recovery. Observe/operator commands (the reconcile pass behind `cw list`/`cw status`/`cw start`, `cw spawn close`/`complete`, `cw bg`/`done`/`resume`, session prune, `dev-queue unblock`, `doctor --reap`, `orchestrate retire`) now opt in to a bounded wait: they poll for up to 60 seconds, then fail with an error that names the lock path and the wait, says how to find the holder (`lsof`), and what to do if `cw dev-queue serve` is wedged or merely slow. The default `sessions_lock()` stays unbounded and `CW_SESSIONS_LOCK_TIMEOUT_S` (`0` makes a single attempt; an invalid value falls back to the default and warns once) applies only to those opted-in callers: sites that take the lock after an irreversible side effect (spawn, executor launch, codex review results, Stop hook, `cw result emit`) must never time out, or a live worker would be orphaned and its task re-spawned. `cw dev-queue serve` skips a tick whose reconcile cannot take the lock and retries on the next one. A skipped tick records no `dispatch.tick` event: the external `cw watchdog tick` liveness check alarms once the newest `dispatch.tick` is older than `max(4 * tick_interval_seconds, 600s)` and so covers a wedged-but-alive loop, while the in-loop `dispatch_loop_stale` page fires only for a client whose last tick is older than 90 seconds, left pending work behind and is not executor-blocked (it stays quiet if that last tick was idle). The context-file lock used by the hook write paths now shares the same poll helper (`cw._flock`); its contention handling and 0.01s poll are unchanged, but a non-contention `OSError` from `flock` now fails open immediately (the write is skipped) instead of being retried until the 0.5s budget ran out. `cw doctor --reap` is bounded (a wedged holder surfaces as an error); the `cw orchestrate run --lane` reap consumer stays unbounded so a lock timeout can never end that unattended loop.
- **A finalize session's final `AUTO_DEV_RESULT` is no longer dropped when its opencode log also quotes an earlier one, and a refused dead-session result now pages once (#2490).** The opencode harvest joined every `text` event into one string before looking for a sentinel, so a log in which an earlier event quoted another stage's result (or the skill's worked example) carried two blocks and the parse failed with `multiple_result_blocks`. That join is a confirmed defect, reproduced with a composed log (no capture of the original incident's session log exists); it fits the ticket's second reported variant but is not proven to be what produced it. In that shape the worker's real result is replaced by `opencode_no_output` and its disposition lost: a `merge_gate_blocked` / `prior_pipeline_pr_open` result loses `blocked_on_pr`, so the row cannot auto-resume when the blocking PR merges. Harvest and `cw queue peek` now share `parse_last_sentinel`, which scans the `text` events one at a time and takes the last real block for the row's own ticket (new `cw.auto_dev_result.parse_last_block`). Placeholder and documented-example blocks are skipped. A block that claims a different ticket (a sibling's result the worker read, an earlier ticket's quote) is ignored entirely, so a quoted foreign result is never applied to the row; with no block left for this ticket the harvest falls back to the retry-eligible `opencode_no_output`. Ticket ids compare by exact string equality, with one tolerance: when the row's ticket id is all digits (a bare numeric task id such as `940`), a claim of `#940`, `GH-940` or `gh-940` also matches, since the worker is only told "ticket 940" in prose and may echo any of those. A block discarded for a ticket mismatch is logged at WARNING with the claimed and expected ids. A block whose JSON does not decode (a quoted sibling with a `...` elision) is attributed by the `"ticket_id"` pair in its text, so it no longer displaces the real result. A malformed or truncated final block for this ticket is reported as unusable instead of being swapped for an earlier valid one (a frame split across events is joined first). Only an open marker followed by a payload start (an optional `>>>`, an optional code fence, then `{`) counts as a frame: a later event that merely mentions the marker in prose, such as "I emitted the <<<AUTO_DEV_RESULT>>> sentinel above", changes nothing. A bare fenced-JSON result with no sentinel markers is still accepted, as `parse_stdout` does (#337). Separately, when the local dead-process harvest synthesizes a result that the stage-mismatch guard refuses, nothing can ever send a matching one. That refusal used to repeat every tick (`sentinel.stage_mismatch` each time) with the worker's outcome never applied and nobody paged. It now emits one `session.needs_attention` with `paused_status=sentinel_stage_mismatch_dead_session` and only then latches the refusal on the session, so a failed page write leaves the session un-latched and it is paged again next tick (at-least-once, never silence). The latch holds only while the row is still bound to the session (any row for the ticket id with that session id in an occupied status, as the router decides it): once the row moved on, the dead session is offered again and completes. The page's `breadcrumbs` name what the dead worker reported, the row's live stage and the recovery command, `cw spawn close --confirmed-dead --requeue <session-id>` (see `docs/events.md`). Not established or not covered: where the incident's `stage2_impl` stage label on a finalize session came from is unknown (tracked in #2512: the legacy liveness handle defaults to `aider`); the idle, phantom and stalled sweeps latch a stage-mismatch refusal without paging (#2513); #2417 liveness (a dead PID that still reads `live`) and the resolver's import/export-union conflict shape are not covered.

## [1.63.0] - 2026-10-02

### Changed

- **A ticket's size no longer pages the operator; only a forbidden-area touch, the operator's own `scope_hint: large`, or a degraded review does.** Plans over 10 files or 500 lines ("Large") parked at `plan_pending_approval` for a manual `cw dev-queue approve` even when they were exactly what the operator's ticket defined. Every plan amendment invalidated the approval and asked again. Large reviews parked a second time at `review_pending_approval` after a clean fix loop.
  - Both gate recipes are now on by default: `gate_recipes_enabled` defaults to `true`, and both per-recipe floors are on.
  - Their predicates moved to `cw.reconcile.gate_predicates`.
  - `auto_adopt_clean_plan` releases a Large plan park unless it touches a forbidden area, the row carries operator `scope_hint: large`, the draft has no valid `plan_draft_fingerprint`, or the row already holds an approval for that exact draft (a loop guard). It no longer requires the two signoff markers, which a Large park never writes, so it can now fire on the gate it exists for. An unreviewed plan is released back to PLAN through the #968 same-stage requeue for Plan Quality Review (its ambiguity scan already ran in the round that parked); a reviewed one advances to IMPL. A row with an armed finalize hold is never auto-approved at review and still pages.
  - `auto_approve_clean_review` no longer blocks on `must_fix_initial` (findings the fix loop already resolved) or `deferred` (recorded out-of-scope follow-ups). It still requires health `PROCEED`, no forbidden-area touch, and at least one reviewer run.
  - Dispatch no longer emits `session.needs_attention` for a Large park that a recipe will release on the next reconcile tick.
  - Each release still emits `gate.auto_approved` and posts an audit comment on the ticket. `gate.auto_approved` is no longer forwarded to the operator channel by default; add it to `operator_channel_forward.event_types` to be notified. `gate.auto_approve_failed` and `gate.auto_approve_held` still forward, because each marks a row a person must look at.
  - Scope growth still parks for the operator through its own detectors: the plan stage's ambiguity scan and Product Manager Reviewer, `plan_scope_drift`, and the codex fix-loop fence.
  - To restore manual approval of every Large gate, set `gate_recipes_enabled: false` in `orchestrator.yaml`. To do it for one lane or ticket, set `gate_recipes: {<recipe>: false}`.
- **`cw review settle` runs from the operator's main checkout.** It refused every directory without a `.claude/cw-context.json` reporting `headless: false`, so an orchestrator session acting for the operator was rejected and every settle came back to the operator by hand. It still refuses a dispatch worker (`headless: true`), a context file that is unreadable or has no boolean `headless`, and a linked git worktree with no context file (where a worker whose context was lost could be standing). ADR-0016 invariant 8 is amended to match.
- **The orchestrator skills decide in-scope gates themselves.**
  - `/cw-followup` adjudicates codex MUST_FIX findings against the ticket's sources of truth: the ticket body, approved plan, pre-flight resolutions, recorded operator decisions and linked RFCs. It settles an out-of-scope, already-decided or non-reproducible finding with a cited `--reason`, and requeues a real in-scope defect into the fix loop. It escalates to the operator only a finding that raises a product question or would grow scope. Once every remaining MUST_FIX finding is settled on those grounds, it may also ship past them with `cw dev-queue approve --override-must-fix`, giving the same citations as the reason.
  - `/cw-followup` and `/cw-fanout` approve an in-scope plan gate with `cw dev-queue approve`. This replaces the prose approval comment `/cw-fanout` prescribed, which is not plan-approval evidence and re-parked the ticket. It also replaces the `--proceed-from-plan` flag `/cw-followup` named, which does not exist.
  - `/orchestrate-sprint`'s decision-ownership table is updated to match.

## [1.62.1] - 2026-10-01

### Fixed

- **The codex review fix loop can no longer grow a ticket past its plan or revert the branch it is fixing (#2485, #2492):** before a fix cycle is committed, a new fence (`cw.codex_fix_loop.fence`) measures the branch's net diff against its merge-base with the cycle's changes staged. A path the cycle leaves differing from the default branch must be in the plan's `## Files Modified` manifest or the cycle-0 reviewed diff (which already carries any `--scope-drift` grant IMPL honored); otherwise the cycle parks `codex_fix_scope_drift` instead of committing. Removing out-of-scope code passes, because a deleted or restored file drops out of the net diff. The fence is skipped when the plan has no parseable manifest. A cycle that empties the branch diff, or restores more than half of the branch's changed files to their default-branch content without an open finding naming them, parks `codex_fix_reverted_branch`. Both parks leave the rejected changes staged and uncommitted, and set `blocker.recovery_hint` to say where they are and what to compare. Every fix prompt now carries scope rules (resolve an "out of scope" finding by removing the code, not improving it; do not revert or re-add earlier commits; no new config flags or env vars unless a finding requires one) and, when a manifest exists, the list of files it may change. `empty_diff_blocked` from the codex review now sets `blocker.recovery_hint` too. It says whether the branch has no commits (requeue at IMPL) or carries commits that net-cancel, and when it does, names the codex fix-cycle commits and the pre-fix-cycle commit to compare against.

## [1.62.0] - 2026-09-30

### Added

- **`cw guide` now opens with a Vocabulary section, the single place the system's terms are defined (#2256, #2257, #1679):** one canonical name per thing — ticket vs. task (queue row), client vs. lane, session vs. worker vs. surface (and the three id-spaces behind one worker), purpose (a static spawn label) vs. stage, the three unrelated "status" enums (task, session, sentinel), park / `blocked_on_user` / disposition / `blocked_reason` / advisory note / gate, sentinel = result = `AUTO_DEV_RESULT` and how `last_result` is written (emit, harvest, salvage), approve / requeue / unblock / signoff, the two attempt counters, and the reconcile sweep words (phantom, stalled, leaked worker, orphan, reap, wedge). README's workflow section points at it. `cw dev-queue tasks` gains an `UNPRODUCTIVE` column beside `ATTEMPTS`, since `unproductive_attempts` is the counter the attempt ceiling actually compares.

### Fixed

- **Text that contradicted the mechanism it described now says what the code does (#2256, #2257):** the `DEFAULT_GLOBAL_ATTEMPT_CEILING` comment, `config/CONFIG_REFERENCE.md`'s `orchestrator.yaml` sample and concierge note, and the runbook's attempt-cap recovery section all claimed the ceiling capped raw `task.attempts` "across all kill causes"; the one enforcement site compares `unproductive_attempts` (#1750), and each now says so. `cw dev-queue approve`'s plan-requeue message said the row "treats it as operator approval" while `cw guide` said the row "is not approval evidence"; both now state the actual Checkpoint 1 rule — the row's `plan_approved_at` + `plan_approved_fingerprint` are the evidence, honored while the approved draft is unchanged or no operator comment postdates the approval, and `--post-marker` is audit-only. `cw result --help` listed ten of the fourteen sentinel statuses, said `schema_version` must be 1-4, and stated `pr`/`blocker` invariants that `merge_pending`, `merge_gate_blocked`, `empty_diff_blocked` and `stale_dispatch` violate; README's gate table lacked the last two statuses; README and `CONFIG_REFERENCE.md` said a "fourth purpose" exists where the enum has five (`fix`); README's "Sentinel as state" architecture bullet reused the word for something that is not the sentinel; `cw dev-queue unblock --help` called `SALVAGE_PARKED` a ticket state (it is a session `reap_reason`); `cw guide` still listed the deprecated `cw orchestrate watch` without pointing at `cw board`, and omitted the `orchestrate-sprint` and `queue-issues` skills; `CLAUDE.md` documented a `cw switch` command that does not exist.

- **`cw codex migrate-legacy` recovers every live pre-RFC-0014 codex session once, so the boot sweep can be retired (#2389, RFC 0014 B1):** a legacy codex session (no liveness handle, review run on a `serve` thread) is matched with the boot sweep's predicates, except that an unreadable or missing worktree/`cw-context.json` is counted and parked instead of silently dropped. Each session's worktree is scanned for a live codex writer first; a live, possibly-live, or unscannable writer leaves the session untouched and unresolved. Otherwise the session is revalidated under `sessions_lock` and routed through the A1 harvest gate, now the public `cw.reconcile.local.act_on_codex_harvest_candidate`, which returns a typed `CodexHarvestOutcome` and, for this caller, writes a `SESSION_COMPLETED` audit event with `reason: codex_legacy_recovery`, `legacy: true`, the gate reason in `detail`, and null `pid`/`start_time_ns`. A lost row transition is now reported (`TRANSITION_LOST`) rather than counted as a requeue or park: `_park_running_task_blocked_on_user` returns whether it parked. Per-session outcomes and counts persist to `~/.local/share/cw/codex_legacy_recovery.json` as they happen; a corrupt marker is a hard error. A partial run (exit 1) is retried by re-running; a completed marker makes later runs a no-op. `--json` prints status, counts and unresolved sessions. Recovery and reversal steps are in `docs/dispatch-runbook.md`.

## [1.61.0] - 2026-09-29

### Added

- **A pre-dispatch tracker-MCP gate now blocks claiming a PLAN/IMPL-stage ticket whose branch settings verifiably drop the tracker MCP plugin (#2442, closes #2415):** `src/cw/dispatch/tracker_mcp_gate.py` resolves a per-client, opt-in `ClientConfig.tracker_mcp_gate` config and reads `.claude/settings.json` (or its configured path) off the ticket's target branch via `git show`, and parks the ticket `BLOCKED_ON_USER` with the new `tracker_mcp_gate` disposition (`blocked_reason: tracker_mcp_unavailable_pre_dispatch`) when the configured plugin id is verifiably absent or `false` in `enabledPlugins`. Any ambiguous or unreadable state (no branch yet, missing/malformed settings file, an `enabledPlugins` shape that doesn't match the documented object or list form) fails open — dispatch proceeds rather than blocking on a signal it can't trust. Wired into the pre-claim screening step alongside the existing gates, and documented in `config/CONFIG_REFERENCE.md` with the new client config field and status row.
- **`impl_comments_unreadable_after_regress` is now a recognized operator-unavailable blocker reason, and an unrecognized-reason breadcrumb now carries a slice of `blocker.details` (#2415):** `OPERATOR_UNAVAILABLE_BLOCKER_REASONS` gains the new reason for an IMPL Orientation step whose live tracker-comment fetch fails after reaching the stage via `_stage_regress` — the operator/tracker is unreachable, not the implementation broken. `_breadcrumb_for_reason` (Rule 5's `SESSION_NEEDS_ATTENTION` breadcrumb) now takes the full `blocker` payload and, for any still-unrecognized reason, appends up to 200 chars of `blocker.details` (trailing `…` only when truncated), so an operator can triage an invented reason from the breadcrumb alone. `auto-dev-impl.md`'s Orientation policy changes from warn-and-continue to hard-block when tracker comments are unreadable after a regress.
- **The opencode worker prompt now threads `--session-id` so it can push its own sentinel instead of only validating it (#2430):** `_spawn_fire_and_forget` passes the session id it creates into `preflight_fn` (widened from `Callable[[]]` to `Callable[[str]]`), and `OpencodeExecutor`'s pre-flight builds its PLAN/IMPL/REVIEW prompts with that session id via `build_stage_prompt`'s new optional `session_id` parameter. A known session id switches `_sentinel_rules()` to an emit-first flow — `cw result emit - --session-id <sid>` with a `field.path` fix-and-rerun loop — mirroring the detached Claude daemon's `emit_cli` primary path (#2382); `session_id=None` keeps the prior validate-only text byte-identical. Any other non-zero exit records a `cw_result_emit_fallback: <reason>` friction entry and falls back to validate-only, so a `cw` CLI outage never blocks the sentinel. `LocalExecutor`'s `preflight_fn` is updated mechanically (aider never uses the sid).
- **The crash-only local harvest sweep now has a codex branch with an audited clean-requeue gate (#2387, RFC 0014 A1):** `LocalLivenessHandle.backend` admits `"codex"`, and a codex session whose recorded PID has died is branched out of `_act_on_local_harvest_candidates` before any result synthesis — no sentinel is synthesized or routed, and its ticket is never counted as harvested. The four checks `cw.reconcile.codex_boot` requeues on (`reap_policy: auto`, codex fix loop off, worktree clean apart from the review verdict, HEAD unmoved since the review's baseline) are all evaluated; all passing requeues the task (`TICKET_REQUEUED`, reason `codex_harvest_clean_requeue`), any failing parks it `BLOCKED_ON_USER` (`codex_review_orphaned_at_harvest`). The session closes `COMPLETED`/`CRASHED` only after a `SESSION_COMPLETED` audit event carrying the executor, status transition, every gate check's result, and the dead PID/start-time is recorded; a failed audit write transitions nothing. Dormant until `CodexExecutor.spawn()` stamps a liveness handle (RFC 0014 A2, #2388).
- **`cw dev-queue move` can now edit a queued ticket's priority in place (#2312):** a new `--priority`/`-p` option lets an operator reprioritize an already-queued row without cancel+requeue. `--to` is now optional; at least one of `--to`/`--priority` is required. Fires a new `ticket.reprioritized` event distinct from `ticket.moved`.
- **A new audit-only `session.result_emitted` event is recorded on every accepted `last_result` write (#2439):** `emit_result_locked` records the event (session id, ticket id, client, lane, stage, `last_result_source`, status, a payload digest, actor, and timestamp) before `save_state`, mirroring `revoke_plan_approval`'s event-first ordering. It never fires on a refusal and carries no routing/consumption semantics of its own — the Stop hook remains the sole completion-event source — so an operator can answer "who wrote this session's result, and when" without reconstructing it from logs.
- **Step 4a's headless merge gate is now content-aware instead of path-only (#2431):** the gate narrows the branch/PR file intersection with a new `check_merge_gate_overlap.py` filter script, honoring a client's `merge_gate_ignore_paths` config (threaded via cw-context v11), and escalates any surviving overlap to `git merge-tree --write-tree`, blocking only on a genuine textual conflict or a tooling failure (fail closed). Every open pipeline PR is evaluated and the gate blocks once, after the loop, naming each conflicting PR.
- **Dispatch no longer advances IMPL→REVIEW past an unconcluded FINALIZE-regress merge (#2421):** a new IMPL-scoped gate, `dispatch/impl_gates.py::_should_gate_for_unconcluded_finalize_regress_merge`, parks the row `BLOCKED_ON_USER` (disposition `unconcluded_finalize_regress_merge`) when a FINALIZE-origin regress is in play and either `MERGE_HEAD` is still set in the ticket's worktree, or the regress was merge-caused and the branch head has not moved; unmeasurable git state fails closed. Merge-caused is a new `TicketTask.finalize_regress_merge_conflict_detected` (dev-queue schema v43), stamped from a live `cw.branch_ahead.merge_in_progress()` probe at both `_stage_regress` call sites (Rule 5a and `cw dev-queue requeue --regress`) and cleared with `finalize_regress_branch_head`. A non-merge regress with an unchanged head is left to #1717's REVIEW-side repeat signal. `auto-dev-impl.md`'s Stage 2 spawn prompt gains a pre-completion `MERGE_HEAD` self-check: commit and push the resolved merge, or exit `blocked`/`merge_in_progress`.
- **`cw event record` now rejects a `stage.entered`/`stage.errored` payload whose `stage` or `prev_stage` falls outside the closed headless-contract §10.2 stage vocabulary (#2429):** `src/cw/models/enums.py` gains `StageIdentifier` and its derived `STAGE_IDENTIFIERS` membership set; `queues.py` validates `payload.stage` (required) and `payload.prev_stage` (optional) against it and refuses to record an out-of-enum value, mirroring the existing unknown-event-type rejection. `orchestrate.py` drops an out-of-enum value from `last_stage` instead of persisting it, and every `stage.entered`/`stage.errored` invocation across the auto-dev command docs was audited to stop swallowing the rejection (dropping stray `|| true`).

### Changed

- **The codex review now runs as a detached `cw codex run` subprocess instead of an in-process daemon thread (#2388, RFC 0014 A2):** `CodexExecutor.spawn()` goes through the shared `cw.executor.core._spawn_fire_and_forget` skeleton exactly as `LocalExecutor`/`OpencodeExecutor` do — a new `_codex_preflight` writes `cw-context.json`, runs the review-only and binary checks, stamps the session id onto the RUNNING dev-queue row, then `RealCodexJobRunner` launches `python -m cw codex run <ticket> --stage review --session-id <sid>` in its own session (output to `.cw/codex_driver.log`, full parent environment inherited) and the session records a `LocalLivenessHandle(backend="codex")`. The subprocess completes the session through the door itself, so a review survives a `cw dev-queue serve` restart, and the dormant A1 codex harvest branch (#2387) now sees real data as the crash-only fallback. The boot-time orphan sweep (`cw.reconcile.codex_boot`) now skips any codex session carrying a liveness handle, so a restart no longer parks or closes a live detached review; it keeps covering pre-migration, handle-less sessions until B2 retires it. `_spawn_fire_and_forget`'s `preflight_fn` now receives the persisted `Session` (not just its id) and runs inside the crash guard, so any pre-flight exception completes the session `COMPLETED`/`CRASHED` instead of leaving it `ACTIVE`. `CodexExecutor`'s constructor takes a `FireAndForgetRunner` in place of its `CodexRunner` and `background` seams, and the `StageExecutor` protocol comment no longer carves codex out as an exception to the liveness-handle invariant.

### Fixed

- **A result a worker already staged with `cw result emit` is no longer left unrouted when its Stop hook defers on `background_tasks` (#2458):** `signal_stop` returned on a non-empty `background_tasks` list before it looked at the session at all, on the assumption that another Stop would fire once the background work drained. That wakeup is not guaranteed (#1889), and the idle sweep deliberately skipped every emit_cli session, so the Stop hook was the only authority that could route such a result. A worker could therefore sit `RUNNING` forever with a valid `stage_complete`/`shipped`/`blocked` result on disk, and no event and no mutation to show for it. This is fixed on both sides. (1) The Stop hook now takes a lock-free peek before deferring. If a staged emit_cli result is present, it routes the dev-queue task immediately through a new `complete_session=False` mode of `_resolve_and_complete_headless_session`. Only the session's own completion (`SESSION_COMPLETED` and the daemon stop) waits for the background work, except that a `BlockedResult` landing the row `FAILED` still stops the leaked daemon at once. With nothing staged, it defers exactly as before. (2) The idle sweep now routes a live DAEMON session's staged emit_cli result as `ROUTE_EMITTED_SENTINEL` once `sentinel_unrouted_check_seconds` has passed, porting the phantom sweep's dead-session equivalent. It audits the staged result rather than re-emitting it, and a stage-mismatch refusal stamps the existing #1149 refusal marker so the candidate is not re-offered. It holds off while the worktree's `agent_spawn_stamp` shows background work outstanding and a deferring Stop has refreshed that stamp within `fix_loop_await_deadline_minutes`, so it never stops a daemon under a subagent that is still draining. In addition, `cw spawn close` routes a staged result before falling back to the #317 cancel, so closing such a session no longer forces a manual `requeue --from-cancelled`. A residual case, a staged result that fails reconstruction when the transcript has no sentinel either, now logs a WARNING and fires a signal-only `session.needs_attention` with `paused_status=sentinel_unroutable` (row left `RUNNING`, not escalation-eligible; see `docs/session-disposition.md` §6d). `reconstruct_staged_sentinel` now logs its validation errors instead of returning `None` silently. No `failed` sentinel status exists to cover here: `failed` is a dev-queue row status, not an `AutoDevResult` status. The `sentinel_unroutable` page itself could still repeat on every subsequent Stop once `background_tasks` drained to empty: the drained-transition Stop never consults the peek flag that gates the `background_tasks`-pending fast path, so it unconditionally re-derived the same still-unroutable bail and re-paged every time. A new, narrowly-scoped merged flag on `session.last_result` (distinct from the routed-only `_SENTINEL_PARTIAL_ROUTE_CONSUMED_KEY`, and never read by `holds_staged_emit_result`) now dedups the WARNING and the `SESSION_NEEDS_ATTENTION` page to once per still-unroutable condition, without blocking the idle sweep or `cw spawn close` from later routing the same staged result if reconstruction or the transcript parse eventually succeeds.
- **A finished worker no longer occupies its worktree forever, blocking its ticket from ever re-dispatching (#2480):** `cw.session.done_session`, `cw spawn close`, and `cw spawn complete --force` now stop the session's daemon surface (`NativeDaemonClient.stop`) both on the normal completion path and on an already-COMPLETED session — previously each of the three had a path that flipped a session to COMPLETED without ever calling `stop()`, and `cw spawn close`/`spawn complete --force` refused outright on an already-completed session instead of clearing a stray surface. Separately, `cw.worktree.live_home_reason` no longer counts every daemon-roster entry as occupying a worktree: a roster worker now counts as live only when its `surface_ref` names a cw session still in a NON-terminal status (`NativeDaemonClient.list_live_worker_homes`, new); one whose session is already TERMINAL, or has no matching cw session at all, is excluded. A new `cw.reconcile.leaked_workers` sweep — run unconditionally every reconcile tick, and mirrored as a `cw doctor` wedge finding / `--reap` remedy — stops any such leaked worker and emits one `daemon.leaked_worker_stopped` audit event per stop, so worktrees left occupied by a pre-fix leak clear automatically on upgrade.
- **`record_event` now validates `stage.entered`/`stage.errored` payloads for every internal producer, not only `cw event record` (#2443):** the `stage`/`prev_stage` enum check (#2429) moves from `cw.cli.queues` into `cw.events.record_event` itself, so a direct internal caller of `record_event` — not just the CLI — is rejected on an out-of-enum value. `cw.reconcile.fix_dispatch`'s internal `s3_fix_loop` marker, which had no dedicated §10.2 stage member, now routes through `StageIdentifier.S3_REVIEW_STARTED` with its fix-loop identity carried in the open `phase`/`cycle` payload fields instead.
- **pytest no longer accumulates whole-suite temp trees on the shared tmpfs (#2474):** `[tool.pytest.ini_options]` now sets `tmp_path_retention_policy = "failed"` and `tmp_path_retention_count = 1`, so a run keeps only failed-test tmp dirs and at most one run's basetemp. A full unit run previously left ~220K files under the default basetemp on the shared 1M-inode `/tmp` tmpfs, and three runs exhausted it on 2026-09-27, taking down every headless worker on the host.
- **Dispatched workers no longer write scratch files to the shared `/tmp` tmpfs, and dispatch refuses to spawn onto a mount low on free inodes (#2470):** the companion fix to #2474 for the same 2026-09-27 outage — #2474 stopped the *test-runner* side from refilling `/tmp`; this stops every *dispatched worker* from writing there at all. Claude (`native_daemon._spawn_clean_env`, covering fresh, interactive and resumed spawns), aider (`local_runner.build_env`), opencode (`opencode_runner.build_env`) and codex (`codex_runner.build_codex_run_env`, inherited by every per-role `codex exec`) now each call one shared `cw.worktree.apply_worker_tmpdir` helper that creates `<worktree>/.cw/tmp` and force-sets `TMPDIR`/`TMP`/`TEMP` to it, overriding any inherited value. The claim-time disk-pressure gate gains an inode dimension: a client is held PENDING when free inodes on its worktree-base mount fall below `max(disk_pressure_min_free_inodes, disk_pressure_min_free_inode_fraction × total)` (new `OrchestratorConfig` fields, defaults 50,000 and 0.05; btrfs-style zero-total mounts never gate), the `dispatch.tick` skip and `gate.disk_pressure_bypassed` payloads carry `disk_free_inodes`/`disk_min_free_inodes`, and the first exhausted probe per episode fires a per-client `session.needs_attention` with `paused_status: host_tmp_exhausted` (latched in the `dispatch_state.json` sidecar under `host_tmp_probe`). `cw doctor` reports the same thresholds as one `worker-tmp/<client>` check per client. The remaining bare `/tmp/` scratch writes in `auto-dev-finalize.md` (conflicted-file list, now in the worktree's `.cw/`) and `auto-dev.md`'s Stage-2 gate fence (now under its exported `$TMPDIR`) move off `/tmp` too.
- **The impl-stage scratch caches `/auto-dev-impl` writes no longer collide across workers that share a machine-wide or inherited `$CW_SESSION` (#2315):** the impl-comments cache moves from a fixed `/tmp/impl-comments-$CW_SESSION.json` to `$GUARD_ROOT/.cw/impl-comments.json`, and Step 2.5 gate 2's touched-files/approved-extra-files scratch outputs move from `/tmp/touched_files-$CW_SESSION`/`/tmp/approved-extra-$CW_SESSION` to `$SESSION_WT/.cw/touched-files.txt`/`$SESSION_WT/.cw/approved-extra.txt`. All three now key on the worker's own worktree (`$GUARD_ROOT`/`$SESSION_WT`, both already unique per client+ticket by construction) rather than on `$CW_SESSION`, which is not guaranteed unique across concurrent workers on the same host. Documentation and executable-fence tests only; no `src/cw` production code changed.
- **`cw dev-queue approve` now warns when the ticket body was edited after the plan it is approving was drafted, and Checkpoint 1's no-delta approval alternate no longer lets a body edit through (#2311):** an operator-initiated PLAN-stage approve compares the `body_sha` persisted in `.cw/plan-draft.md`'s `plan-stage-last-evaluated` marker with a SHA-256 of the live GitHub ticket body (new `cw.gh.fetch_issue_body`). On a mismatch it prints an advisory warning on stderr naming the safe order (edit the body, `cw dev-queue requeue <ticket> --client <client> --stage plan` while parked, then approve), returns it under the new `body_drift_warning` result key, and records a new `plan.approval_body_drift_warned` audit event. The check never blocks or mutates the approval, and skips silently for Linear-tracked clients, a missing worktree or marker, and a failed fetch. In the docs, Checkpoint 1's row-path condition (b) and its fingerprint mismatch sub-case now cite the *Fast-path composition requires a third condition* rule, so a `body_sha` mismatch disqualifies the Operator-authority-delta alternate there as it already did in Step 1a.0b.
- **Plan-stage premises that are already verified or change no code no longer park the ticket (#2432):** the Product Manager Reviewer's premises block gains a mandatory `Impact: NONE | CODE-AFFECTING` line, and a `NONE` paired with a non-empty `Impact-Reason:` sub-bullet routes the premise into the existing `self_verified` bucket ahead of the three-way `Verified` split, regardless of its `Verified` value; a bare `NONE` or malformed token fails closed to `CODE-AFFECTING`. The `Verified:` line is now a bare closed token with its citation and reason moved to separate `Citation:`/`Reason:` sub-bullets, and a citation whose line number merely drifted is re-cited rather than parked. Parse failures of either line are tallied in a new `malformed_verified_count` (`stage.entered` payload and a `## Pending Verification Scan` note). At the parse boundary, a premise item carrying `impact: "none"` plus a non-empty `impact_reason` is now dropped by the same coercion as #1325's resolved items (renamed `_downgrade_exempt_premises`), downgrading to `stage_complete` when none remain and logging one two-count warning. No `schema_version` bump.
- **A Variant B park no longer holds its lane slot forever when its blocking PR is closed without merging (#1920):** `release_stale_gated_tasks`'s Variant B cross-reference scan previously matched only `MERGED` blocking PRs, so a park whose blocker PR was closed unmerged had no mechanical release path. The scan now also matches `CLOSED`-unmerged blocking PRs via a new `_closed_pr_numbers_by_client` helper (sharing the `_merged_pr_numbers_by_client` traversal logic), releasing the task to `PENDING` the same way a merge does.
- **`cw dev-queue approve` can now release a per-ticket `--hold-finalize` hold after a clean review (#2410):** `finalize_gate_held` is now recognized as a releasable approval-gate disposition alongside the other gate-held states, so a ticket parked with `last_result.status == "stage_complete"` and `blocker.reason == "finalize_gate_held"` can be approved straight through to finalize instead of getting stuck requiring a manual requeue.
- **The stalled sweep no longer claims a live session's own `cw result emit` result out from under its Stop hook (#2435):** a live headless session's `cw result emit` (EMIT_CLI) never flips `session.status`, so a still-running worker can hold a terminal-shaped sentinel while status stays ACTIVE/IDLE. `_append_foreign_result_candidate` previously offered such a session as a stalled-sweep candidate anyway, racing that worker's own Stop hook — the actual routing authority for its own emitted result. A first-line guard now withholds any session whose `last_result_source` is `EMIT_CLI`, deferring entirely to the Stop hook.
- **The stalled sweep no longer lands a live worker's mid-pipeline `stage_complete` terminal COMPLETED after `cw result emit` (#2426):** since `cw result emit` (#2382) is write-only and never flips `session.status`, a still-live headless worker's out-of-band emit could be discovered by `stalled.py` as a terminal-shaped foreign result and completed straight to `COMPLETED` at whatever stage it happened to be, even though `stage_complete` is an intermediate stage-advance status. `_append_foreign_result_candidate` now reclassifies an `INTERMEDIATE_ADVANCE_STATUSES` foreign result (today exactly `stage_complete`) as `ROUTE_EMITTED_SENTINEL` and routes it through the same stage-aware authority the phantom sweep already uses, so the task advances to its next stage instead. A stage-mismatch refusal latches (mirroring the phantom/idle sweeps' existing convention) so a stale claim is not re-offered forever.
- **`cw dev-queue wait` no longer reports a requeued ticket terminal off a stale sentinel left in the transcript from its prior run (#2397):** the poll loop now checks `session.last_result` — the RFC 0012 harvest-authority one-door field, `None` on a fresh `Session` after requeue — before any transcript parse, so it is structurally immune to a leftover terminal-shaped `AutoDevResult` surviving in the transcript file. The transcript parse is demoted to feeding only `_check_stale_attention`'s `BlockedResult` partial-write guard, which is now narrowed from suppressing ATTENTION on any non-`None` sentinel to only a `BlockedResult`, so a stale terminal-shaped sentinel in a dead worktree can no longer silently swallow a genuine ATTENTION signal.
- **No transcript-age comparison decides a task or session transition on the #1406 or #1281 veto paths for opted-in clients (#2405, ADR-0014 audit):** the unrecognized-reason `BlockedResult` catch-all (`status_unknown`, `multiple_result_blocks`, any unrecognized reason) now shares #2401's `_requeue_blocked_result_under_cap`, re-queuing to PENDING under `_VALIDATION_FAILED_MAX_ATTEMPTS` and landing FAILED (with `last_blocked_result`) only at the cap, whatever the transcript's age; `session.sentinel_liveness_vetoed` is retired (historical only) and sub-cap re-queues emit `sentinel.blocked_result_requeued`. The phantom sweep's already_refused veto (`session.sentinel_stage_mismatch_vetoed`) now fires purely off `sentinel_mismatch_veto_cap` for clients with `sentinel_mismatch_veto_enabled: true`, so a stale or unlocatable transcript is vetoed for up to the cap's ticks instead of falling straight through to `CRASH_COMPLETE`/`BLOCKED_ON_USER`; transcript staleness stays on the event as a diagnostic `stale_minutes` (`null` when unlocatable). Both changes retain per-client rollout gates and shadow/rollback paths. The now-unused `now` parameter is removed from `_apply_sentinel_to_task` and `_route_blocked_result_to_task`. ADR-0014's Consequences section records the remediation.
- **Sprint decision scope boundaries (#2392):** Resolved-decision text now stops at blank lines and Markdown headings, so trailing prose and subsections no longer leak into generated ticket scopes.

### Removed

- **Leftover tmux/cmux scaffolding from the pre-1.0 multiplexer backend:** CI (`ci.yml`, `nightly-native.yml`, `release-tag.yml`) no longer installs tmux, since no test uses it; the unused `cmux` pytest marker and the `src/cw/cmux.py` ruff per-file ignore (that module no longer exists) are gone from `pyproject.toml`; and `scripts/install.sh` and `/install-cw` no longer tell macOS users to install and run cmux. The schema-v5 `surface_ref` migration that clears legacy pane IDs is unchanged.

## [1.60.0] - 2026-09-26

### Added

- **First-class, auditable operator override for a codex MUST_FIX park (#2205):** `cw dev-queue approve <ticket> --override-must-fix --reason "..."` records a durable `TicketTask.must_fix_override` (dev-queue schema v42) on a row parked for `codex_must_fix_findings`. The record carries actor, reason, the verdict's `reviewed_sha` and the `fingerprint_v1` identity of every MUST_FIX finding, and is audited as a `TICKET_APPROVED` event. It is stamp-only, so the operator still runs `requeue --stage finalize`. Because that requeue clears `blocked_reason`, the override rides to the FINALIZE worker as `queue_metadata.must_fix_override` (cw-context schema v10). A new `auto-dev-finalize.md` "MUST_FIX Override Verification" step runs the stdlib `check_must_fix_override.py` gate before any PR is created or reused. A blocking verdict with no matching override (stale `reviewed_sha`, moved HEAD, a different finding set, or an unreadable verdict) now parks with `codex_must_fix_findings` instead of shipping. A matching override ships, with an `## Operator override` section in the PR body. `REVIEW_VERDICT_JSON_RELATIVE_PATH` moves to `cw.review_findings`.
- **The codex review fix loop now parks early when it is diverging instead of running to `--max-cycles` (#2394):** a new `codex_fix_loop_divergence` module tracks, per cycle, how many originally-found MUST_FIX findings have been resolved and how much cumulative churn (via the shared numstat parser) the loop has produced; `is_diverging()` trips once the loop has resolved no original finding for 2 consecutive cycles and cumulative churn exceeds `max(150, 50% of the pre-loop diff)`. `run_review_with_fix_loop` seeds the tracker from the cycle-0 findings and pre-loop diff, checks convergence first (a cycle that clears every finding still exits clean), and otherwise parks with the new `fix_loop_diverging` blocker reason, a per-cycle breakdown in `blocker.details`, and a new `review.fix_loop_divergence_detected` event.

### Changed

- **Headless workers now record their sentinel with `cw result emit -` instead of only validating it (#2382):** every `/auto-dev*` stage command's pre-emit gate is now the new *Sentinel emit rule* in `auto-dev.md` — run `cw result emit -` from the session worktree root, fix every `field.path: message` error it reports and re-run until it exits 0, then frame the recorded JSON. The recorded copy is what the Stop hook routes on (#536 emit precedence), so the bytes cw validated are the bytes cw acts on; the framed transcript block remains the display copy and the parse fallback when nothing was recorded (denied or unknown command, opencode workers). `cw result emit` validates strictly, without the transcript parser's leniency coercions. A worker that falls back to the frame (denied or unknown command, or any other non-validation failure) records `cw_result_emit_fallback: <reason>` in `friction_highlights` so the fallback rate is visible. RFC 0012's out-of-scope bullet on worker-invoked emit is superseded by a new Amendment there.
- **`RealAiderRunner`/`RealOpencodeRunner` and `LocalExecutor`/`OpencodeExecutor` now share one spawn/launch/harvest implementation instead of two near-identical copies (#2369):** a new `cw.executor_launch._launch_logged_subprocess` replaces the byte-identical `launch` methods on both runners, and a new `cw.executor.core._spawn_fire_and_forget` now owns session create, pre-flight, launch, liveness-handle store, door completion and the crash guard for both `LocalExecutor.spawn` and `OpencodeExecutor.spawn`, with each executor injecting only its own pre-flight and a pre-bound blocked-result constructor. Harvest now dispatches on the new `LocalLivenessHandle.backend` field (state schema bumped to v19, `CW_STATE_SCHEMA_VERSION = 19`) via a backend-keyed synthesizer registry instead of probing for `.cw/opencode.log`, so an opencode run that never wrote its log is still harvested as opencode and a stray log in an aider worktree no longer misroutes it; unknown backends fall back to git synthesis, matching the previous default. A pre-v19 handle is migration-filled with the new `DEFAULT_LOCAL_LIVENESS_BACKEND` ("aider") constant, and the migration now logs a warning naming the session id when it does. `LocalExecutor`/`OpencodeExecutor` constructors are retyped from `AiderRunner`/`OpencodeRunner` to the shared `FireAndForgetRunner` Protocol (no behavior change).
- **`cw.dispatch.claim` is now a package split by concern instead of one 1800-line module (#2378):** `claim.py` becomes `claim/__init__.py` (pure re-export of all 39 names) plus six new submodules — `events.py` (the five per-task `dispatch.tick`/`SESSION_NEEDS_ATTENTION` emitters), `claimed_row.py` (`_find_running_row`, `_revert_claimed_task_to_pending`, `_park_running_task_blocked_on_user`, `_stamp_spawn_success`), `codex_capability.py` (the TTL-cached capability probe/gate, now also home to `_SpawnOutcome`), `lane_stats.py` (`_lane_occupants_for_client`/`_lane_stats_for_client`), `screening.py` (the occupancy/backoff/fix-dispatch/stale-PR/attempt-ceiling screen, `resolve_occupied_ticket_ids`, `_claim_next_pending`), and `spawn.py` (the worktree-provision + spawn path, `_spawn_claimed_task`, the hook-context conflict router, the approved-plan bypass). All moves are verbatim (no behavior change); the package no longer re-exports any imported name, so a stale flat-path test patch now fails loudly instead of silently no-opping.

### Fixed

- **`plan_draft_fingerprint` can no longer reach the queue malformed, and `cw result emit` recomputes it from the draft on disk (#2382):** a 62-character copy of a 64-character digest was stamped by `cw dev-queue approve` and re-opened the approval gate on every round. The `AutoDevResult` schema now rejects any non-null fingerprint that is not a 64-character lowercase hex digest (naming the length), `_stamp_plan_approval` records `None` with a warning for a pre-existing malformed value, and `cw result emit` treats a non-null fingerprint only as a claim that a draft is in hand — the digest it records is computed by cw from the target session's own `<worktree>/.cw/plan-draft.md` (never the invoker's cwd, so `--session-id` from another directory cannot bind a foreign draft; or the new `--plan-draft <path>` option), exiting 1 with no state modified when a claim has no draft file. A session that already carries a terminal result short-circuits to the existing 'already recorded' outcome before binding or validation. An already-persisted `last_result` carrying a malformed fingerprint is reconstructed with the value nulled (warning names the length), so the new validator cannot make a legacy recorded result unreconstructable on the Stop-hook or phantom-sweep path. The computation moved to `cw.plan_fingerprint.compute_plan_draft_fingerprint` (shared with the #2342 promotion gate) and now strips all six bookkeeping-line kinds the named rule lists, where the promotion gate's private copy stripped three.
- **A deterministic-parse `BlockedResult` no longer lands a live worker's RUNNING task terminal FAILED on the first occurrence, with no diagnostic (#2401):** `schema_version_unsupported` and other deterministic-parse failures now re-queue to PENDING under the same evidence-based attempt cap as `validation_failed` (`_VALIDATION_FAILED_MAX_ATTEMPTS`), landing FAILED only once the cap is reached, and every such FAILED landing now records `TicketTask.last_blocked_result`. A new `sentinel.blocked_result_requeued` event traces each sub-cap re-queue. Closes the #2077 incident where this bypassed the #1406 liveness veto (which remains unchanged and unwidened — the fix is a repeat-count cap, not a clock, per ADR-0014).
- **Approving a reconciled plan draft now promotes it to `.cw/plan.md`, instead of leaving the drift gate re-reading the stale pre-reconciliation plan forever (#2342):** `approve`'s direct plan→impl advance now calls a new `cw.dev_queue.plan_promotion.promote_plan_draft`, which fails loud (aborts `approve`, records nothing) on an I/O error and is a no-op when there is no draft to promote. Reported via a new `plan_promoted` key on `approve`'s return dict and CLI output; the `SCOPE_ROUTING_DECISION` audit event payload is unchanged.
- **A durable PLAN approval can now be revoked before new resolutions apply, closing a window where a stale approval survived a resumed draft's edits (#2376):** a new `cw dev-queue revoke-plan-approval <ticket>` command and `cw.dev_queue.revoke_plan_approval` clear `plan_approved_at`/`plan_approved_fingerprint` under the dev-queue lock, recording the audit event before mutating the row (event-first ordering — no rollback machinery, since a failed save leaves the still-bound fingerprint unable to match the revised draft).
- **A completion-routing race can no longer let the generic `dirty_worktree` backstop clobber a session's own already-classified result (#2355):** the codex fix-loop's completion path writes `Session.status=COMPLETED` and `last_result` synchronously, but the `SESSION_COMPLETED` event that lets `consume_completed_sessions()` route the task with the correct, already-classified reason fires later (after a slow GitHub API call). If `reconcile()` sampled the worktree in that window, a local-commit/push failure looked dirty and got stamped `disposition="dirty_worktree"` over the more specific reason `last_result` already carried. `revert_timed_out_tasks()`/`revert_completed_silent_tasks()` now leave a RUNNING task untouched entirely for 60s after `Session.completed_at`, giving the event-driven router a chance to run first; a missing `completed_at` gets no grace (fail-safe), and behavior past the window is unchanged.
- **`cw review verify-fixes` no longer downgrades a `"fixed"` disposition to `"dropped"` when the fix deleted the whole cited file outright (#2420):** `_fix_is_substantiated` now credits a fix diff carrying a `deleted file mode`/`+++ /dev/null` block for the finding's file as touching every line inside it, for both file-level and line-anchored findings, so no spurious `review.fixed_disposition_downgraded` event or downgraded-count is produced for a correct whole-file fix.

## [1.59.0] - 2026-09-25

### Added

- **New `cw codex run` subprocess entry point (#2386):** `cw.codex_driver` and its thin `cw codex run --stage <review|impl> --session-id <id> <ticket>` CLI wrapper give the codex review stage a process-boundary driver (RFC 0014 S1 / ADR-0018), re-deriving the session/task/client from persisted state instead of a Python closure. `--stage review` runs the same completion payload `CodexExecutor`'s in-process daemon thread produces today; `--stage impl` exits non-zero, naming #1550, until that stage is implemented. Not yet wired into `CodexExecutor.spawn()` — this ticket adds only the entry point.
- **A `cw review verify-fixes` downgrade now leaves an event and a sentinel count, not only a log line (#2009):** each `"fixed"` disposition that `verify_fixed_dispositions` walks back to `"dropped"` now emits one `review.fixed_disposition_downgraded` event, recorded at the point of the downgrade and correlated to the ticket. The event payload carries the finding's file, lines, severity, summary, reviewers and `disposition_detail`. The count also reaches the terminal `AUTO_DEV_RESULT` sentinel as the new advisory `review.downgraded_disposition_count` field, which is `null` when the producer did not report it, with no `schema_version` bump (headless-contract Note A15). **Breaking for hand-written payloads:** `cw review verify-fixes` now requires `ticket_id`. `auto-dev-review.md` Step 3c sends it and records the count for the sentinel.
- **`occupancy_gate_enabled` operator escape hatch for #2077's pre-claim worktree-occupancy screen (#2396):** new `OrchestratorConfig` field (default `true`, gate stays enforced), plus a nullable per-client `ClientConfig` rollout override, resolved and gated exactly like `pr_gate_enabled` — the global setting is the explicitly audited emergency control, while a client override can stage the bypass before the I/O-bearing `resolve_occupied_ticket_ids` precompute runs at all. `live_home_reason` fails a claim closed on any indeterminate read, so a broad misclassification could otherwise silently stop every PENDING task for a client from being claimed with no `dispatch_tick` failure; either setting skips the precompute and falls back to #2077's post-claim `WorktreeOccupiedError`/`HookContextConflictError` handling, which still refuses a genuinely occupied worktree, just one claim later.

### Fixed

- **Approving a reconciled plan draft now promotes it to `.cw/plan.md`, instead of leaving the drift gate re-reading the stale pre-reconciliation plan forever (#2342):** `approve`'s direct plan→impl advance now calls a new `cw.dev_queue.plan_promotion.promote_plan_draft`, which fails loud (aborts `approve`, records nothing) on an I/O error and is a no-op when there is no draft to promote. Reported via a new `plan_promoted` key on `approve`'s return dict and CLI output; the `SCOPE_ROUTING_DECISION` audit event payload is unchanged.
- **A durable PLAN approval can now be revoked before new resolutions apply, closing a window where a stale approval survived a resumed draft's edits (#2376):** a new `cw dev-queue revoke-plan-approval <ticket>` command and `cw.dev_queue.revoke_plan_approval` clear `plan_approved_at`/`plan_approved_fingerprint` under the dev-queue lock, recording the audit event before mutating the row (event-first ordering — no rollback machinery, since a failed save leaves the still-bound fingerprint unable to match the revised draft).
- **The dispatcher no longer claims a ticket whose worktree its own live session already holds, and no longer charges the resulting spawn failure as an unproductive attempt (#2077):** a pre-claim occupancy screen (`resolve_occupied_ticket_ids`) now checks every PENDING task's per-ticket worktree via the same `live_home_reason` liveness predicate `create_worktree`'s reuse-refresh already uses, before the row is ever claimed — reported via a new `DispatchSkipReason.WORKTREE_OCCUPIED` `dispatch.tick` event, distinct from `spawn_error_backoff`. As a safety net for the remaining race window, a `HookContextConflictError` whose referenced session is independently confirmed genuinely live (not just non-terminal in cw state) is now released the same no-charge, no-breaker way `WorktreeOccupiedError` already was, and its error message no longer tells the operator to close a session that is actively working. `CodexExecutor` now carries `native_daemon` like `ClaudeNativeExecutor`, so the check also covers codex-backed lanes.
- **`resolve_project_config_auto_merge` no longer silently treats a missing shared config reader as "auto-merge allowed" (#2373, follow-up to #2046):** when the shared `cw.project_config` module can't load (no source tree, no installed `cw` package), it now reads `config_path` directly with PyYAML, which is already confirmed importable at that point, instead of returning `None` and letting callers fall back to allowed/required even when `.claude/project-config.yaml` explicitly sets `pr.auto_merge: false`. Also fixed: the repo root used to look up the config was derived from an unverified `config_path.parent.parent` guess, which only worked when `config_path` was exactly `<root>/.claude/project-config.yaml`; it now reads exactly the path it was given.
- **The auto-dev impl stage's gate worktree and temp directory no longer live on `/tmp` (#2400):** Step 2.5 built its gate worktree at `/tmp/gate-wt-<session>` and ran the full gate suite with the default `TMPDIR`, so on hosts where `/tmp` is a RAM-backed tmpfs a few workers gating at once could exhaust it and turn every command on the host into `ENOSPC` (observed twice on a 28G tmpfs). The gate worktree now defaults to `${CW_GATE_ROOT:-/var/tmp}/cw-gate-wt-<session>`, and the gate commands run with `TMPDIR` under the same root.

## [1.58.0] - 2026-09-25

### Changed

- **Approving a Large-scope plan by tracker comment now requires an explicit token (#2074):** the resumed-draft approval check previously accepted *any* operator comment posted after the park as approval, so an unrelated reply (a question, or an answer to a different item) could silently clear the Large-scope gate. The comment path now requires a standalone comment containing `<!-- auto-dev-comment-approval -->`, which stops counting once a later `## Pending Verification Scan` or `## Blocking Review Findings` comment posts. `cw dev-queue approve <ticket>` (fingerprint-bound) is unchanged.

### Fixed

- **Every unconditional `gh pr merge --auto` call site now honors `pr.auto_merge: false` in `.claude/project-config.yaml` (#2046):** `ship-it.md`, `auto-dev-finalize.md`, `review-monitor.md`, and `cw-session-watch/SKILL.md` each armed auto-merge unconditionally, so a lane that disabled auto-merge could still have it armed by any of these four independent call sites. A new shared `prep_pr_finalize.py check-automerge-allowed` gate reads the config once (`automerge_allowed()`) and all four call sites, plus `/prep-pr` Step 9's own `--require-automerge` check, now consult it before arming or requiring auto-merge; any other config state (absent file/key, `auto_merge: true`, unparseable YAML, no PyYAML) still permits arming as before, only an explicit `pr.auto_merge: false` disables it.
- **Aider and opencode workers no longer die when Ctrl-C hits the parent `serve` process (#2367):** their children inherited the parent's foreground process group, so a `SIGINT` delivered to that group killed the fire-and-forget worker along with the serve process it was meant to outlive. `RealAiderRunner` and `RealOpencodeRunner` now launch their children with `start_new_session=True`, putting each worker in its own session so it survives the parent's interrupt.
- **Every `git` subprocess now ignores an inherited `GIT_DIR`/`GIT_WORK_TREE`, not just the three call sites #2232 fixed (#2264):** when `cw` ran inside a git hook, sixteen git calls, among them the review diff capture, the codex fix-loop commit, the `cw review --base` check, collision detection, the doctor wedge and skills-drift checks, and the dispatch `stage_base_ref` stamp, inherited the hook's `GIT_*` variables and silently answered for the hook's repository instead of the worktree they were given. `cw._git` now provides `run_git()` and `git_output()`. They strip `GIT_*` themselves and take no `env=` argument, so a caller cannot skip or override the strip, and every git call outside the spawn, daemon, worktree-GC and worktree-package helpers now goes through them. `config._is_git_repo`'s hand-rolled copy of the strip was removed.
- **A REVIEW session's fix-loop dispatch handoff no longer goes stale and respawns a plain review, looping (#2204):** when a REVIEW session's sentinel reported `blocker.reason=fix_loop_pending_dispatch`, its dev-queue row stayed RUNNING by design, but the session itself went DAEMON COMPLETED — and the generic crash/phantom/stall/timeout backstop reverts (`_revert_running_tasks_for_sessions`, `revert_timed_out_tasks`, `revert_completed_silent_tasks`, `_apply_phantom_queue_mutations`) only exempted a row carrying a mid-turn usage-limit act, not one carrying an unconsumed `pending_fix_dispatch`/`fix_dispatch_session_id`. A same-tick revert reparked the row PENDING before `run_fix_dispatch()` ever saw it, which then classified the stranded handoff as stale, dropped it, and paged `SESSION_NEEDS_ATTENTION`/`STAGE_ERRORED` — leaving the ticket to be reclaimed into a fresh, looping `/auto-dev-review`. A new shared `_is_backstop_exempt` predicate composes the existing `_is_fix_dispatch_held` claim-path exemption with the usage-limit-act check, and all four backstop-revert sites now consult it.

## [1.57.0] - 2026-09-25

### Fixed

- **A blocking fix-loop survivor is no longer rendered as suppressed, and the blocking-branch history note no longer goes negative (#2352):** `_survivors_only_verdict` stamped a still-blocking cap-exit survivor with the same `"deferred"` disposition literal `review_adjudication` uses for a non-blocking, operator-issued decision, so the renderer displayed a blocking MUST_FIX as suppressed. A new `"unresolved"` `Disposition` value is now used exclusively for this producer, and the renderer's no-annotation check treats it like `"fixed"`. Separately, once `_admit_new_must_fix` lets a genuinely-new MUST_FIX finding into the fix loop mid-run, `review.deferred` can exceed `review.must_fix_initial`, and subtracting the two produced a negative "resolved" count; the history note now renders both counts independently when `deferred` exceeds `must_fix_initial` instead of deriving a resolved count by subtraction.
- **The codex review fix loop now pushes every commit it makes, instead of leaving it only in the local worktree (#2354):** `_commit_fix_cycle` committed each fix cycle and returned without pushing, so an unpushed fix commit was either discarded by finalize's reset-to-origin (#2216) or parked the ticket `dirty_worktree` when the session exited (#2324). Each committed cycle now runs `git push origin HEAD:refs/heads/<branch>` and verifies the fetched origin tip matches, and a push failure or mismatch parks through the existing commit-failure path. As a backstop, a clean review exit whose HEAD is still not on `origin/<branch>` gets one self-heal push, and parks as `codex_unpushed_at_exit` if that also fails. Finalize's Step 4c.2 now pushes any local commits origin lacks before `git checkout -B` resets to origin, and BLOCKs naming the SHAs rather than resetting when that push fails.
- **Pipeline PR titles now describe the whole change instead of the branch's first commit (#2362):** with no `--title`, `/ship-it`'s Tier 3 titled a PR after the branch's oldest substantive commit, usually a building block such as a helper or a parser tweak, and squash-merge carried that subject into main. Finalize now composes `<type>(<scope>): <summary> (#<ticket>)` from `.cw/plan.md`'s `## Summary` (falling back to the ticket title) and passes it to `/prep-pr --title`.

## [1.56.0] - 2026-09-24

### Added

- **`cw dev-queue approve <ticket> --scope-drift <paths>` approves operator-directed scope growth that parked a ticket at `plan_scope_drift` (#2337):** the comma-separated paths are recorded on the dev-queue row (schema v40), bound to the branch's origin head at approval time, and the ticket re-queues at IMPL. The next session's Step 2.5 gate 2 passes them to `check_plan_scope_conformance.py` (now v2, `--approved-extra-files`) as an allowlist while the approved head is still an ancestor of the pushed branch; a force-push voids the approval and the gate blocks again. Previously the only way past a legitimate review-round growth was a hand requeue that re-parked on the same drift. The `approve` command now lives in `src/cw/cli/dev_queue/approve.py`.
- **`cw`'s reconcile tick now re-evaluates codex live-writer orphan parks, not just the boot-time pass (#2307):** a live-writer orphan park created by `codex_boot`'s boot-time scan previously sat until the next restart before reconcile would re-check it. A new codex live-writer repark sweep runs on every reconcile tick, scoped to the tick's own loaded clients, and re-checks each linked park's session before acting: a session belonging to a different client than the ticket, or one resumed between detect-time and act-time, is recognized as stale and the link is cleared rather than closed or requeued — only a genuinely still-orphaned, non-terminal session is closed.

### Fixed

- **Every dev-queue stage operation now resolves a lane's `pipeline.stages` override consistently, instead of only per-stage executor/model pinning (#2216):** `approve`, `add`, `requeue`, next-stage routing, sentinel classification, and claim/plan-bypass now all route through the shared `resolve_pipeline_stages` helper, so a lane's `pipeline.stages` override wholly replaces the client default for every one of those operations rather than only some of them.
- **A codex repark orphan is now closed regardless of its non-terminal status, and its stale-session reason constant is shared with `codex_boot` instead of duplicated (#2307).**
- **A usage limit hit mid-turn by a running worker is now detected, arms the lockout, and frees the slot without charging an attempt (#2324):** a headless worker whose turn hit the account usage limit never left the daemon roster — its transcript just ended on `You've hit your weekly limit · resets Sep 26, 11pm` with no sentinel — so the phantom sweep never saw it, no `usage_limited_until` lockout was armed, and the RUNNING row held its lane slot for over an hour. A new reconcile sweep, `cw.reconcile.usage_limit_mid_turn`, detects a roster-present session whose last content-bearing transcript record is that message with no sentinel anywhere, arms that client's lockout to the message's parsed reset time (or `usage_limit_backoff_seconds` when it does not parse), and emits `dispatch.usage_limit_armed` plus `session.needs_attention` with `paused_status: "usage_limited_mid_turn"` naming the reset. The row move is gated by the lane's `reap_policy`, like the phantom sweep: under `auto` the row reverts to PENDING with `next_eligible_at` at the reset (so the claim gate releases it then), the session closes COMPLETED with the new `completed_reason: "usage_limited"` (not a crash), and its surface is stopped; under the `signal_only` default the row parks BLOCKED_ON_USER with `disposition: "usage_limited_mid_turn"` and the session is left alone for an operator. Neither charges `unproductive_attempts`. Because that act spans the daemon, `sessions.json`, the dev queue and the event inbox, which cannot commit together, it is decided by one write-ahead intent on the row — the new `TicketTask.usage_limit_act` (dev-queue schema v41; older rows load with it unset) — and every reconcile tick that finds the intent resumes the act, doing each remaining step once: arm the lockout, record the audit events (at-least-once, keyed by a new `act_started_at` payload field), and under `auto` re-check the tail, stop and close the session, then transition the row, which clears the intent. A tail that changed before the stop abandons the act and leaves the session running. While the intent is set, the phantom sweep, the completed/timed-out session backstops and the liveness page leave the row alone, so an act interrupted at any point is finished on a later tick without charging an attempt. `parse_usage_limit_reset` now also reads the month-day form (`resets Sep 26, 11pm`) this message uses — previously it recognised only a bare time or a weekday, so a real weekly-limit reset always fell back to the flat one-hour window. `resolve_usage_limited_until` moved from `cw.dispatch.loop` to `cw.dispatch_state`, next to a new `record_usage_limit_armed` that is now the one `dispatch.usage_limit_armed` audit for both the spawn path and the mid-turn sweep, so reconcile shares them without an import cycle. See `docs/events.md`.
- **`cw doctor` now surfaces a DAEMON session stuck `ACTIVE`/`IDLE` with no daemon surface and no local liveness record (#2237):** such a row was skipped by `compute_drift()` (so neither the reconcile phantom sweep nor `wedge/active-no-daemon-entry` saw it) while dispatch still counted it against the client ceiling. The new advisory wedge class `wedge/active-null-liveness-orphan` reports it past `SPAWN_GRACE_SECONDS` with the exact `cw spawn close <id>` command, and `cw doctor --reap` never mutates it (ADR-0014: absence plus elapsed time is not evidence of death). `CODEX_BACKEND` sessions are excluded, since `codex_boot`/`codex_reparks` own them (#2285/#2307). A session whose backend cannot be resolved (no ticket id in its name, no `clients.yaml` entry, no RUNNING row, or a RUNNING row owned by a different session) still gets a finding, with a "could not resolve its executor backend" recipe.
- **An ambiguous session name no longer resolves to an arbitrary row (#2237):** `find_by_name_or_id` returned the newest row whose name matched, so `cw spawn close <client>/auto-dev/<ticket>` could hit an already-completed sibling and refuse while the live same-named session kept its slot. A name that matches more than one session now raises `AmbiguousSessionIdentifierError`, and every name-accepting command (`bg`, `done`, `resume`, `peek`, `start --parent`, `spawn close`, `spawn complete`, `orchestrate workers`/`parent`, `result emit --session-id`) exits non-zero listing each candidate as `<id>  <status>  started <started_at>` and asking for an id. An id is always unambiguous. `cw bg --all` now backgrounds each session by id, so duplicate names cannot trip it. `tests/test_ambiguous_session_lookup_guard.py` pins every `find_by_name_or_id` call site to a classified allowlist.

## [1.55.0] - 2026-09-24

### Added

- **`external_state_block` is a new `AUTO_DEV_RESULT` blocker reason for a `/prep-pr` BLOCK whose root cause is state external to the branch (#2320):** a base-branch-state classifier in `auto-dev-finalize.md` now inspects a collapsed `/prep-pr` BLOCK for evidence the failure came from `origin/main`, not the branch's own diff, before defaulting to the generic `agent_block`. It parks `BLOCKED_ON_USER` at FINALIZE without regressing to IMPL — regressing wasted an attempt IMPL could never fix, since the branch's own code wasn't the problem (fixes the #2304 incident class).

### Fixed

- **A reuse fast-forward that brings in `.gitmodules` changes now syncs submodules instead of leaving them stale (#2233):** `create_worktree(refresh_on_reuse=True)`'s fast-forward (#2213) could land new or moved submodule commits without ever running `git submodule update`, leaving the reused worktree's submodules pointing at the old commits -- a silently wrong tree one level below what #2213's occupancy refusal protects. After a successful fast-forward, when the new HEAD carries a `.gitmodules` file, the reuse refresh now re-checks occupancy (a session can start during the sync's own network fetch, exactly as it can during the fast-forward's) and runs `git submodule update --init --recursive`. A sync failure is logged and reported through the same `ReuseRefreshReport.notes` friction channel a failed fetch or fast-forward already uses -- never raised, worktree left usable -- and repositories without `.gitmodules` see no change. With more than one submodule, a failure partway through can leave the sync partial (some submodules registered but none checked out), which alone can make the worktree read as uncommitted-dirty on the *next* reuse refresh's occupancy check until a human re-syncs it by hand; the note and docstring now say so.
- **A never-pushed reused worktree with no commits of its own is no longer left permanently stale (#2328):** the reuse refresh's `BRANCH_ABSENT` case previously stopped unconditionally, even when the branch had zero commits beyond `origin/<default_branch>` and that default branch had moved on. It now fetches `origin/<default_branch>` and fast-forwards to it (through the same occupancy and `--ff-only` safety as the pushed-branch path) when the branch has no commits of its own, and leaves it untouched with a friction note when it does.
- **Locked re-finds of a RUNNING dev-queue row now match the caller's own row, not the first duplicate (#2219):** several write paths re-found "their" row under `dev_queue_lock()` by `(ticket_id, client, RUNNING)` alone and mutated the first match, so when two RUNNING rows shared a ticket (reachable via add-after-terminal plus `requeue --from-completed`) the wrong row could be reverted, parked, stamped with a session, or handed a review ledger. A shared `_find_running_row` helper in `src/cw/dispatch/claim.py` now re-finds by exact identity: `created_at` for claim-time callers (spawn-success stamp, spawn-failure reverts, the codex capability gate and dirty-worktree parks) and `session_id` for post-spawn callers. `src/cw/codex_background.py`'s session-id stamp and finding-disposition sync take a required `created_at`, and its failure-path revert matches the review's own session id. `src/cw/doctor/loop_health.py`'s `cw doctor --reap <SESSION>` revert, which had no client filter at all, now matches the reaped session's client and id. The dispatch loop's `SESSION_COMPLETED` consumer (`src/cw/dispatch/loop.py`) now routes through the same helper keyed on the event's own `session_id`; a genuinely legacy event carrying no `session_id` is dropped and logged instead of falling back to a bare `(ticket_id, RUNNING)` match, closing the last such site in `src/cw/`.

## [1.54.0] - 2026-09-24

### Added

- **The codex reviewer's structured verdict is now persisted into the worktree alongside its markdown rendering (#2223):** a new `ReviewVerdictEnvelope` model and pure `render_review_verdict_envelope` function produce a ticket-stamped JSON rendering of a `ReviewVerdict`, written via the existing `_persist_review_verdict` helper (same mkdir/atomic-write/ownership-stamp contract as the markdown sibling) so a downstream consumer can read the structured verdict without re-parsing the rendered markdown.

### Fixed

- **`dependency_unmerged` is now recognized as an operator-unavailable blocker reason (#2260):** `OPERATOR_UNAVAILABLE_BLOCKER_REASONS` and `SIGNOFF_GATE_DISPOSITION`'s classification now include `dependency_unmerged` alongside `push_auth_failed` and `operator_unavailable`, so a ticket split into a dependency chain whose downstream leg can't proceed until the upstream PR merges is treated as a hold on an external dependency — not a broken leg — and routes the same way the existing operator-unavailable reasons do.
- **Stop one unresolvable session/worker record from vetoing every worktree occupancy check (#2240):** worktree occupancy checks previously treated any single unresolvable session or worker record as grounds to defer the whole check, so one stale/bad record could block dispatch from claiming otherwise-free worktrees. Occupancy now skips the unresolvable record instead of vetoing the entire check.

## [1.53.0] - 2026-09-24

### Added

- **A new `cw background-tool-guard-pre` PreToolUse hook refuses backgrounded Bash calls and the Monitor tool in headless workers (#2303):** three Stage-2 impl subagents (#2250, #2280, #2275) wedged the way #2251 fixed only for `/prep-pr`: they ended a turn waiting on a `run_in_background: true` Bash call or a Monitor'd task, and a headless DAEMON session has no completion-notification path for either (the Stop hook's `background_tasks` tracks only Agent-tool spawns, ADR-0003). The guard runs as the third command on every dispatched worktree's `"Bash"` matcher and on a new `"Monitor"` matcher, refuses both shapes with exit 2 in headless workers only, and names the sanctioned retry in its reason: a foreground `timeout`-wrapped call, or the #2291 detached-launch-plus-bounded-poll pattern for work over 600s. Every refusal records a new `guard.background_tool_refused` event (tool name, client, lane, ticket, and the calling `agent_id` when the payload carries one). Default-on, fail-open on any shape it cannot classify, and switchable per lane or globally via the new `background_tool_guard_enabled` config key. `active_headless_context`, `enforce` and `_extract_bash_command` moved into `cw.cli._hook_io` so the three PreToolUse guards share them.
- **A CI gate now freezes released CHANGELOG sections (#2304):** `.claude/scripts/check_changelog_frozen.py` checks `CHANGELOG.md` against the reachable release tags from `[tool.cw.changelog_freeze].since_tag` (`v1.51.0`) onward. Every tag keeps exactly one `## [X.Y.Z]` heading whose body matches the copy the tag captured. At most one untagged version section may exist, and it must be the release in progress, directly under `[Unreleased]` and matching `pyproject.toml`'s version. `[Unreleased]` must exist and come first, and no heading may repeat. It runs as quality gate 7, in CI with `--require-tags` (a checkout without tags fails loudly) and as a pre-commit hook (without tags it warns and passes). Merge resolutions had corrupted released sections six times on 2026-09-23, once through a conflict-free three-way merge that duplicated a heading. The gate caught the sixth before it had itself merged.

## [1.52.0] - 2026-09-23

### Added

- **`cw`'s boot-time reconcile pass now recovers cleanly-orphaned codex sessions instead of leaving them stuck forever (#2285):** at boot, a codex worker session left behind by a crashed or killed writer process is identified via pinned process identity and cwd, and — only when the scan affirmatively proves no live writer remains — its ticket is requeued and its session closed via the shared reap emitter, with each closure individually audited. A lingering LIVE writer is never signaled (no kill path); it is parked instead. Any ambiguity in the scan (an unreadable roster, a deleted-dir cwd, a cwd-normalization error, or a stale boot snapshot overtaken by a newer session) fails closed to a park rather than a guess, and orphan identity is rechecked under lock immediately before a session is closed.
- **`cw dev-queue requeue` now fails closed when the daemon roster is unreadable, instead of assuming no session is live (#2275):** the requeue path already refused to requeue a ticket with a daemon-live session (`RequeueLiveSessionError`); it now also refuses when the roster itself can't be read or parsed, via a new fail-closed `NativeDaemonClient.list_live_session_short_ids_fail_closed()` (returns `None`, distinct from an absent roster's empty set) and a new `RequeueRosterUnreadableError` subclass carrying the roster path in its message. `cw dev-queue drain` reports this refusal as a distinct `skipped_roster_unreadable` outcome (alongside the existing `skipped_live_session`), via a shared `classify_requeue_live_session_error` helper so the CLI, `drain`, and the `auto-fix-ci` review recipe classify the same error the same way. The `auto-fix-ci` recipe also rolls back its one-shot `auto_fix_ci_fired_at` latch on either refusal (compare-and-clear, so a concurrent change to the row is never clobbered), so a transient live-session or unreadable-roster refusal doesn't permanently block a later, successful redispatch attempt. Documented in `docs/dispatch-runbook.md`.

### Fixed

- **The codex reviewer no longer reads its own previous verdicts (#2283):** `_load_operator_comments` rendered the entire ticket comment thread into every reviewer role's prompt, eliding only the `### Settle a finding` payload from pipeline-authored comments (#2210). Everything else in every prior "Codex Review Verdict" comment went in — its superseded scope assessment, its stale out-of-scope file list and its MUST_FIX titles — under a header the prompt tells the model to treat as adjudication input. On a ticket eight rounds deep that was ~90 KB of the reviewer's own earlier output per role per round, and the observed result was exactly what #2213 reported and then could not explain from the (verified-correct) diff: byte-identical verdicts across consecutive runs, MUST_FIX findings citing files absent from the branch, and mis-anchored line citations — the model was quoting the thread, not the code. Comments carrying `AGENT_COMMENT_MARKER` are now dropped entirely; the `_elide_settle_section` regex is gone with them. Exclusion stays provenance-keyed: an operator's own comments, a pasted payload included, still render verbatim, and cross-round memory continues to flow through the structured ledger (`adjudicated_findings`, the voided-findings record), which is the channel designed for it. ADR-0016 invariant 7 is restated accordingly.

## [1.51.0] - 2026-09-23

### Added

- **A `codex_review_unparseable` park now persists a worktree artifact and `prior_attempts_summary` entry instead of leaving a silent, unreproducible dead end (#2280):** when every reviewer role fails to produce a parseable verdict, `_persist_unparseable_artifact` now writes the per-role failure detail to `review-verdict-unparseable.md` (via the shared `_persist_review_verdict` helper, so it gets the same mkdir/atomic-write/ownership-stamp guarantees) and posts it as a ticket comment, mirroring the verdict-present path. `CodexExecutor.spawn()` now also routes through `_write_hook_context` (with a new `write_stop_hook=False` gate, since a codex-review attempt has no Claude turn loop to Stop-hook), so a review attempt gets `cw-context.json` and a `prior_attempts_summary` entry on retry the same way a Claude-session attempt does — previously the context file silently contradicted the event bus about whether review had run at all. Dispatch's Rule 5 evidence-based unproductive-attempt charge now exempts `codex_review_unparseable`, alongside the existing `stale_dispatch` exemption, so a harness-side parse failure no longer ratchets the ticket toward `attempt_cap_blocked` the way a genuine crashloop does. A `_write_hook_context` failure during `CodexExecutor.spawn()` no longer leaks the just-persisted session in `ACTIVE` — it now completes the session (stamping `completed_at`/`completed_reason`, fixed at the shared `_complete_session_via_door` helper for all five executor call sites) before re-raising.

### Fixed

- **Codex reviewer roles no longer self-report `status="degraded"` for gates their own rubric never mandated (#2292):** the shared reviewer prompt's output-schema rules only ever discussed degradation and said nothing about a sandbox baseline or where degraded ends and failed begins, so non-exempt roles (e.g. Data Safety Reviewer) reported `"degraded"` for not running the test suite, `uv`, a linter, or a type-checker even when their rubric never asked for it — parking otherwise-clean reviews at the `review_health_gate`. `_OUTPUT_SCHEMA_RULES` now states plainly that a read-only sandbox is the expected baseline, that being unable to run an unmandated gate is not degradation, that a mandated-but-unrunnable gate is still `"degraded"` (never `"failed"`), and reserves `"failed"` for being unable to evaluate the diff itself.
- **A headless `/prep-pr` no longer wedges finalize by backgrounding a quality gate, the liveness sweep names that wedge, and `cw queue peek` shows the PR it already opened (#2251):** `/prep-pr` Step 7 still re-issued a gate that outran its foreground ceiling with `run_in_background: true` and waited for the harness's completion notification, the exact pattern `auto-dev.md`'s Worker Execution Discipline (#2157) forbids for headless Bash calls: a raw Bash background call has no Stop-hook `background_tasks` tracking, so the completion lands in the transcript as an unconsumed `queue-operation` enqueue record and nothing ever starts the turn that would read it. Step 7's background switch is now interactive-only; in headless mode the foreground ceiling is the gate's total budget and a timeout emits the existing `gate_timeout` block immediately. Interactive mode, `prep_pr_state.py` and its ceilings are unchanged. The liveness sweep gains a fourth distress reason, `unconsumed_queue_notification`, for a stale session whose transcript's last record is exactly such an enqueue; it is gated like `dangling_tool_use` (no outstanding subagent spawn), takes priority over it, and carries the redacted, truncated notification text in `breadcrumbs`. It still fires only at the top staleness bucket and remains signal-only (ADR-0014). `cw queue peek` now falls back to the last GitHub PR URL found in a `tool_result` block when no `AUTO_DEV_RESULT` sentinel names a PR, so a session wedged before its finalize sentinel no longer shows `pr -` after `gh pr create` succeeded; URLs in assistant prose are not treated as evidence.

## [1.50.0] - 2026-09-23

### Fixed

- **`.claude/review-verdict.md` is no longer git-tracked, and its persisted copy now carries an ownership stamp (#2279):** the durable verdict file #2095 introduced was committed and merged to `main` like any other file, so a fresh worktree cut from `main` (or from a sibling ticket's branch) inherited whatever verdict text that ancestor commit happened to carry — a finalize agent reading the file for context could pick up another ticket's review as if it were its own (observed via #1409/#2232, both of which merged the file's then-current contents to `main`). ADR-0016's F10 follow-up flagged this exact route as the ledger's one remaining leak: "the same rendered review text... is written to the git-tracked `.claude/review-verdict.md`... strip the section from the persisted artifact, or stop tracking the file." This closes it via the second option — `.gitignore` now excludes the path and the previously-tracked copy was removed from the index (the on-disk file in existing worktrees is untouched). `_persist_review_verdict` also now prepends a one-line ownership stamp, `<!-- cw-review-verdict-owner ticket_id=<id> reviewed_sha=<sha> -->`, ahead of the rendered verdict, and `auto-dev-finalize.md` instructs the finalize agent to check that stamp against the current ticket before treating the file's content as informative — a mismatched, missing, or malformed stamp means the file is stale or foreign and its content is disregarded. The file was never authoritative for the halt/ship decision either way; the dev-queue disposition and the stage's own review-completeness checks remain the only authority.
- **`create_worktree` can now fetch and fast-forward a behind, unoccupied worktree on the reuse path, closing the reuse-path fetch asymmetry (#2213):** the first-time path fetched `origin/<branch>` before resolving the branch, but reuse returned the existing worktree untouched, so a per-ticket worktree reused across pipeline stages could sit on a stale HEAD while `origin/<branch>` had moved on. The refresh is opt-in via a new keyword-only `refresh_on_reuse` (default `False`, today's path-only behavior); the dispatch claim path and `dispatch_fix_agent` pass `True`, interactive `cw start` does not. With it set, an occupancy check with local reads only runs first: an unexpected checked-out branch, unsaved work (uncommitted, untracked or unpushed, per `unsaved_work_reason`), a live session homed on the path (the shared `live_session_worktree_paths`, extracted from the worktree GC, narrowed to catch only `OSError`/`ValueError`, and reporting `None` for "indeterminate" so each caller decides what that means), or a live worker in the daemon roster homed on it (new fail-closed `NativeDaemonClient.list_live_worker_cwds`, sharing one roster parser with `list_live_session_short_ids`; a roster that is not valid UTF-8 is indeterminate too, not a crash) all stop the refresh before any network call, with a DEBUG log naming the path and reason. Those refusals mean two different things (`RefreshOutcome`), and one flag used to carry both. An unexpected branch or unsaved work is `NOT_REFRESHED` (the tree is the caller's, just not up to date: it is returned and used as-is), and so are a diverged branch, a refused fast-forward, a failed fetch, an absent remote branch and an OS error; only a fast-forward is `REFRESHED`. A live session, a live roster worker, or an indeterminate read of either is `OCCUPIED_BY_LIVE_SESSION` (another worker may be operating in the tree), which `create_worktree` now RAISES as a new `WorktreeOccupiedError` (carrying `path` and `reason`; a `WorktreeError`, but deliberately not a `StaleWorktreeError`, so nothing ever removes an occupied tree) instead of returning a path a spawn could use. Paths are compared after normalization on both sides (`Path.resolve()`, plus an explicit `stat()` because Python 3.13's non-strict `resolve()` silently swallows a symlink loop), and unreadable session state, an unreadable roster or ANY path that cannot be normalized (`ELOOP`, `EACCES`, `ENOTDIR`, `ENAMETOOLONG`, every other `OSError`) fail closed (occupied); the one exception is a path that does not exist (`FileNotFoundError`), which is a fact rather than a failure to look, so a stale record of a deleted worktree cannot veto every refresh. The reuse refresh fails closed while the worktree GC, which shares `live_session_worktree_paths`, deliberately keeps failing open: do not "fix" one into consistency with the other. Otherwise it best-effort fetches `origin/<branch>` (a network call that can be slow). `fetch_feature_branch` now returns a `FetchResult` (a three-state `FetchOutcome` plus git's exit status and first stderr line as `reason`, so a "not refreshed" says whether it was auth, network or a missing remote) instead of a bool, because the two non-success cases need opposite handling: only `FETCHED` fast-forwards; `BRANCH_ABSENT` (the branch is not on origin yet, an expected state for a fresh ticket) proceeds without a refresh and is not reported as friction; `FAILED` skips the fast-forward entirely rather than moving HEAD to the stale tracking ref it leaves behind, and is reported with git's reason. Every dispatch on `FetchOutcome` or `RefreshOutcome` is an exhaustive `match` ending in `assert_never`, so a new member is a type error and an unrecognized one is never read as fetched. The full occupancy check is re-run immediately before `git merge --ff-only` to `refs/remotes/origin/<branch>`, which happens only when HEAD is a strict ancestor; the re-check narrows but does not eliminate the window in which a session can start, which is accepted because holding a lock across a network fetch is worse. Diverged and `--ff-only`-refused worktrees are left as they were with a WARNING. Submodule synchronization after a fast-forward is deliberately NOT part of this change (it is tracked separately and will be built on these refusal semantics). `create_worktree` takes an optional `refresh_report` (`ReuseRefreshReport`) out-parameter: its `notes` receive exactly one single-line entry, naming the worktree and the reason, for each refresh failure the caller cannot otherwise see (fetch failed, fast-forward refused by git, diverged, an OS error), and its `outcome`/`reason` carry the verdict, filled in before `create_worktree` returns or raises (the occupancy refusal does not depend on the report: it is the exception). `dispatch_fix_agent` prepends the notes to the fix agent's prompt and, on `WorktreeOccupiedError`, raises the existing transient `HookContextConflictError` before ANY later mutation of that worktree (the `git fetch`, the merge of `origin/<default>` into it, the hook-context write and the spawn), because refusing only the fast-forward and then merging into and spawning onto a tree a live worker is using defeats the guard; unsaved work alone does not stop that dispatch. The dispatch claim path (`dispatch/claim.py`) previously passed no report and so discarded the refusal and spawned a second worker into the occupied tree; it now handles `WorktreeOccupiedError` with its own narrow `except` (not the stale-worktree branch, which removes a tree, so an occupied tree is never removed): nothing is spawned, and the row returns to PENDING as a release of the claim (`attempts` restored, no `unproductive_attempts` charge, `spawn_error_count` untouched, held off for 30 seconds so the same tick cannot re-claim it and starve the tickets behind it). The outcome sets a new `occupied` flag rather than `spawn_error`, so a long-lived occupant never trips the lane circuit breaker. The stale-worktree branch itself (a wrong-branch tree that `create_worktree` refuses with `StaleWorktreeError`, which the claim path force-removes so the task cannot spin on it) now consults liveness FIRST, with the same predicate, made public as `live_home_reason`: a live session, a live roster worker or an unreadable state or roster (fail closed) defers the claim through the same occupied-claim handling and removes nothing. Only an unoccupied tree reaches the existing dirty check (parked as `dirty_worktree`), and only an unoccupied, clean one is force-removed. Liveness precedes dirtiness because a live occupant is the stronger reason to leave the tree alone and the dirty check shells out to git inside a directory that worker may be mutating. A session record that names the reused worktree is now refused at claim time, before the spawn-time hook-context guard (#1674) is reached; that guard still covers a record that does not name it. The worktree GC is unchanged and keeps failing open. The refresh itself never resets, force-checks-out or deletes, and never raises for a git or OS failure; the only refresh refusal that raises is an occupied worktree. A branch that is not on origin yet is now logged at DEBUG instead of WARNING (`fetch_feature_branch`'s `quiet_missing_ref`), which also quiets the first-time path. A fast-forward that actually moves HEAD now records one audit-only `worktree.fast_forwarded` event (client, ticket, branch, path, full before/after SHAs; `create_worktree` gained a keyword-only `ticket_id` for it, passed by the claim and fix-agent callers), and nothing is recorded on any path that moved nothing; a failed audit write is logged and never undoes the fast-forward. The fetch-failure warning dedup is now keyed on `(client, outcome, reason)` instead of the client alone, so a different failure for the same client (an auth error after a network error) is reported rather than silenced. The same dedup now also covers the workspace-missing and OS-error (for example a missing `git` binary) failures, which previously warned on every tick for the life of the dispatch loop. This closes the asymmetry only and does not claim to fix the byte-identical review verdicts that prompted the ticket.

### Added

- **`cw session send`, an inbound channel for a paused session, and an `AWAITING_OPERATOR` row in `cw queue peek` (#2212):** a worker that paused to ask a question parked its dev-queue row `BLOCKED_ON_USER` and then sat there — `cw queue peek` only ever queried `RUNNING` rows, so the parked row was invisible where an operator was looking, and the only way to answer was lossy: close the session, requeue the ticket, and let a fresh worker rediscover the context. `cw session send <session> --message/--message-file` now appends the answer to a per-session, append-only mailbox at `~/.local/share/cw/inboxes/<session_id>/inbox.jsonl` (paired with a consumed-cursor file, built on the same `flock`/JSONL/cursor primitives as the orchestrator event bus but scoped per session, so one session's appends never serialize behind another's), emits `session.message_sent`, and then attempts to wake the session — preserving the transcript, the worktree, the dev-queue row and its `BLOCKED_ON_USER` status. `cw queue peek` now enumerates `BLOCKED_ON_USER` rows alongside `RUNNING` ones and tags them `AWAITING_OPERATOR`, with the reason read from `disposition` first (the field the primary park path actually stamps), then `blocked_reason`, then `advisory_note`; such a row returns before the age/idle ladder runs — it is supposed to be idle — and is never listed under "Suggested stops." **The wake is a `--resume` continuity respawn, not a live mid-turn injection, and its scope is restricted accordingly:** it fires only for a session whose owning task is `BLOCKED_ON_USER` or whose `SessionStatus` is `IDLE`, and it makes **zero** calls into the daemon client for any other session. There is no way to deliver into a running `claude --bg` turn (#1889's spike established this), and `SessionStatus` carries no signal finer than ACTIVE/IDLE to tell "mid-tool-call" from "paused, safe to interrupt" — inventing that signal, and live-session delivery on top of it, is deferred to **#2255**. **Operator-visible:** sending to a live, mid-task session queues the message and prints `Warning: not delivered yet`, exiting **0** — durable queuing, not delivery, is the command's reliability bar, and until #2255 that is the expected outcome rather than a failure. Exit 1 is reserved for the cases where nothing was queued at all (unknown session, terminal session, bad flags). Sending does **not** transition the dev-queue row; releasing a park stays the separate, explicit action it always was. `--author` is audit-only and defaults to the local OS username. `queue_peek.load_running_tasks` is renamed `load_attention_tasks`; `AWAITING_OPERATOR_SIGNOFF` is deliberately excluded from it, being RFC 0007's distinct ship-signoff park. See ADR-0017 and `docs/dispatch-runbook.md` §6a.
- **`attention_watch.py` replaces `attention_monitor.sh` as the `orchestrate-sprint` wake-on-event watcher, with a client/lane-scoped idle backstop (#2250):** the sprint monitor's polling shell script is retired in favor of a Python watcher that blocks on `cw event tail --follow` for near-instant wake-on-event delivery, while still enforcing a `--max-idle-seconds` backstop so a filtered watch under a steady, non-matching event stream still ends on time instead of running forever. The resume stamp is now written atomically, and `SKILL.md`, `docs/dispatch-runbook.md`, and `docs/headless-contract.md` are updated to point at the new script; `attention_monitor.sh` and its tests are deleted.

## [1.49.0] - 2026-09-22

### Added

- **Per-record rollback and drift surfacing for the review settle ledger, plus `cw review dispositions` and an enforced arming precondition (#2232, closing the gap ADR-0016 named):** #2210 shipped the durable cross-round disposition ledger and its gated fuzzy claim tier, and its own ADR recorded the hole left behind — "entries never expire, and there is no per-record rollback command" — as a **precondition for ever arming the claim tier**. Both halves now exist. **Rollback is a third `Outcome` value, `REVERSED`, produced by `cw review settle` itself:** paste the SAME `file` and `summary` the original settle used with `"outcome": "REVERSED"` and post the marker, and the ledger's existing newest-`recorded_at`-wins merge withdraws the record. No new command and no second write path, so every guard settle already has — the dispatch-worker refusal, the resolved `actor`, the audit-before-effect ordering, the all-events-then-one-write atomicity — applies unchanged, and `merge_finding_dispositions` stays the one chokepoint (ADR-0016 invariant 11). A reversed record matches neither the exact nor the claim tier (both already ignore anything that is not `REJECTED`, so neither matcher changed) and is **not** rendered into the reviewer's binding "previously adjudicated" block — a withdrawal is the *absence* of a decision, so a `REVERSED` line telling the model the finding was decided would assert the opposite of what it means. It emits `review.finding_disposition_reverted` rather than `review.finding_settled`, because the event *type* carries the semantic in this region by convention: an operator asking "what have I withdrawn" runs one `--type` query instead of filtering settles on payload content. **Staleness is surfaced, never silently expired:** the ledger's identity is deliberately not evidence-anchored (an evidence anchor lapses the moment code moves, which is the memory loss #1838 exists to remove), and the accepted cost is a suppression that outlives the code it was granted for. On every review pass a matched record is now checked — did that file change between the sha the record was settled against and the sha being reviewed? — and on drift the record is **not applied**: the finding keeps blocking, the posted comment reports it under "Settled findings re-raised (the code moved)" with both shas, and a `review.finding_disposition_stale` event records it. The ledger entry is left intact and still applies to any pass where its file has not moved; silent expiry is precisely the invisible mechanical act ADR-0016 exists to refuse. The check fails toward surfacing — an unresolvable ref (a rebase or force-push orphaning the settled sha) or an unreadable worktree reads as drift, so you re-settle rather than suppress against code nobody adjudicated. Its event is advisory and warns on a failed write rather than aborting the pass, the mirror of `review.finding_settled`'s refuse-the-whole-settle posture and for the same reason read the other way round: there the audited act *creates* a durable suppression, here it is *declining* to suppress, which is already the safe outcome and already visible twice over. **`cw review dispositions <ticket>` is the missing inspection view:** read-only and lock-free (modelled on `cw dev-queue tasks`), it lists every record bound to a ticket with an explicit OUTCOME column and, given `--worktree`, a STALE column. Every record is shown whatever its outcome — filtering `REVERSED` out would hide a withdrawal's existence entirely, which is a worse safety failure than showing one clearly labelled. It reads the dev-queue row's last-synced ledger, refreshed after each review pass, not a live fetch of the ticket thread. **The arming precondition is enforced, not merely documented:** a new `disposition_drift_check_enabled` gates the automatic check — a default-**on** global in `orchestrator.yaml` with a bidirectional per-lane override in `clients.yaml`, shaped on `busy_wait_guard_enabled` (#1946) rather than on the claim tier's master-switch-then-floor shape, because this is a *check* presumed wanted rather than a *feature* presumed unwanted — and resolving it `false` on a lane whose claim tier resolves `true` now raises `ClaimTierArmingError` instead of running a fuzzy suppression with its drift protection removed. The refusal fires at the one point both gates are resolved for the same task and lane, before the review is entered, and surfaces through the review thread's existing exception path. The gate governs only that automatic call site: `cw review dispositions --worktree` always computes staleness, because an operator who turned the gate off to debug is the one who most needs the diagnostic. **Operator-visible:** a lane running the claim tier must now also run the drift check; and a settle whose file has moved will re-raise once, reported on the comment, until it is re-settled against the current code or reversed. `docs/events.md`, `config/CONFIG_REFERENCE.md`, `docs/dispatch-runbook.md` and ADR-0016 are updated. **Review round 2** widened three of those contracts. `review.finding_disposition_stale` now carries the full provenance set (`outcome`, `reason`, `actor`, `recorded_at`) alongside the two shas, because a consumer triaging a drifted suppression is asking who silenced the finding and why. `review.finding_disposition_reverted` gained a second emitter: the review pass folding the ticket thread's marker into the durable ledger now records a withdrawal arriving that way, which previously reached the ledger with no audit event at all — it fires once, on the state change, and warns rather than aborting the pass on a failed write. And `cw review dispositions` gained REASON and AGE columns, and now renders STALE as `?` for a record carrying no reviewed sha rather than as `no`: "nothing to compare against" is not "verified unchanged". Both new `git` subprocess calls also run with `GIT_*` stripped, so a `cw` process running inside a git hook cannot have its head lookup or drift diff silently redirected to the hook's repository.
- **`cw agent-spawn-pre` now refuses a forked or untyped subagent in a headless worker, and a `Read Only Helper` agent that cannot write at all (#2211, following #2017):** an impl worker forked a harness subagent for a read-only tracker lookup; the fork inherited the parent's tools *and* its implementation mandate, edited a source file and a test, committed, and pushed to the live feature branch before the parent's stop message won the race — and because a harness subagent takes no `cw` roster entry, cw could not see it start, observe it, or stop it. The existing PreToolUse hook on the `^(Agent|Task)$` matcher (no new hook, no extra interpreter start, and already-provisioned worktrees pick it up on upgrade) now also applies a spawn-shape policy from the new leaf module `cw.cli._subagent_policy`: in a worker whose `.claude/cw-context.json` reports `headless: true`, a `subagent_type` of `fork` (any case) or blank exits 2 with the reason on stderr and writes no stamp, and a spawn that names **no** `subagent_type` at all is refused on exactly the same terms — an unnamed spawn is unrostered for the same reason a forked one is, and additionally leaves no record of what it was permitted to do. Denying that second case was gated on a complete spawn-site inventory, because refusing a caller that has nothing correct to retry with is an outage rather than a guard; `review-sweep.md` was the last gap, and it closed by resolution rather than registration — its six role names (`Bug Hunter`, `CLAUDE.md Auditor`, `Context Checker`, `silent-failure-hunter`, `pr-test-analyzer`, `type-design-analyzer`) were never agent types, only prompt-defined roles already running as implicitly-general-purpose agents, so naming `general-purpose` explicitly preserved behavior exactly. Whether any of the six should become real agent definitions is #2253. Interactive sessions are never affected, and any cwd with no ancestor context file is structurally exempt. New `.claude/agents/read-only-helper.md` carries `tools: [Read, Grep, Glob]` — no `Bash`, `Edit` or `Write` — so an extraction helper is incapable of editing, committing or pushing by capability rather than by prompt; it cannot fetch its own input either, so the parent writes the material to a file and hands over the path. The refusal ships behind `subagent_spawn_guard_enabled`, a default-on global in `orchestrator.yaml` with a bidirectional per-lane override in `clients.yaml`, mirroring `busy_wait_guard_enabled` (#1946). Every previously-untyped spawn site in `auto-dev.md`, `auto-dev-impl.md`, `auto-dev-finalize.md`, `prep-pr.md`, `review-monitor.md` and `review-sweep.md` now names `subagent_type: "general-purpose"` explicitly; `review.md` already named a concrete registered type at all nine of its reviewer sites and is unchanged. **Not addressed here:** nothing refuses or records a *push* from an unrostered subagent — `classify_git_mutation`, its enforcement in `cw guard-cwd`, and the durable `guard.subagent_action` event are deferred in full to #2248, which needs its own empirical capture and toggle first. The Stage 2 impl agent and the Stage 4 finalize agents also remain unrostered harness subagents (residual gap R1).
### Fixed

- **The fix-loop dispatcher no longer rebuilds the remote branch from a template, and stops looping when it cannot find one (#2209):** `dispatch_fix_agent` resolved its remote ref with `_resolve_remote_ref`, which returns the first ref that merely EXISTS (the branch's `@{u}`, else `origin/<branch>`), and only then compared that one ref's tip against the worktree's HEAD. In a cw dispatch worktree git's default `branch.autoSetupMerge` sets `@{u}` to `origin/<default_branch>`, which always exists and is never the fix branch — so whenever the impl agent pushed under a slugified name without `-u`, resolution picked `origin/main`, the post-hoc HEAD check failed, and no later candidate was ever tried. Since #2075 removed the attempt charge from that failure path, the resulting review → failed-dispatch → review cycle was unbounded. `_resolve_fix_remote_ref` now folds HEAD-equality into selection: it walks the impl sentinel's reported branch, then `@{u}`, then the templated `origin/<branch>` guess, and returns the first candidate whose **tip equals HEAD**, skipping one that resolves but is stale rather than dying on it. The reported name comes from a new `_reported_branch` scan of the ticket's sessions (newest-first on `started_at`, first non-blank `str` `last_result.branch`) — no persisted-schema change and no `DEV_QUEUE_SCHEMA_VERSION` bump. `branch` remains the local/worktree key, so the fix session still reuses the review session's worktree. **Operator-visible:** when no rung matches, the row now parks `BLOCKED_ON_USER` with `disposition: fix_dispatch_ref_unresolved` and one `session.needs_attention` (no `stage.errored`, no per-tick repeat) instead of clearing the handoff and reverting to PENDING. Uniquely among the park dispositions, `pending_fix_dispatch` is **retained** — as evidence of the action list the REVIEW round derived, not as a resume point: `cw dev-queue requeue` sets the row PENDING, which stops matching the parked-row exemption (it gates on `BLOCKED_ON_USER`), so the #2142 stale-handoff sweep drops the retained handoff and the ticket is claimed into a fresh REVIEW session (whether requeue should resume the handoff instead is #2265). While parked, the row is exempted from the detect filter and the #2142 stale-handoff drop so it neither consumes a per-tick spawn-cap slot nor has its action list cleared. The disposition is escalation-eligible (paging after 45 minutes) but deliberately outside `HOLD_DISPOSITIONS`, `DRAIN_DISPOSITIONS` and concierge's false-park requeue — auto-requeueing a branch cw cannot locate would re-derive the same failure. Every other `CwError` keeps the existing clear-and-revert path, discriminated by the new typed `RemoteRefUnresolvedError`. Two stale invariant claims are corrected alongside: `fix_dispatch.py`'s module docstring and `core.py`'s #2064 reorder-safety comment both asserted the module is escalation-inert, which the new park falsifies; the reorder stays safe because the one-tick observation delay sits inside the 45-minute escalation grace period. **Not addressed here:** `worktree._resolve_remote_ref` has no production caller left after this change (its own unit tests still exercise it standalone); removing it is a follow-up. Branch-naming standardisation across clients is #2247.
- **`scripts/install.sh` works again on uv >= 0.11 (#2186):** the script used `uv tool install --from "$PROJECT_DIR" ... "claude-workspace[mcp]"`, and uv >= 0.11 removed `--from` from `uv tool install`, so every local-clone install failed before `install-skills.sh` ran. It now builds the PEP 508 direct reference `claude-workspace[mcp] @ file://<path>`, percent-encoding `%`, space, `#` and `?` in the clone path (the `--from` form tolerated those; a requirement string does not). The `MCP_EXTRA_MSG` ImportError hint no longer advises the removed flag either — it points at `./scripts/install.sh`. `package-smoke` now runs `scripts/install.sh` against real, latest uv and asserts the receipt records `extras = ["mcp"]`, so a future uv CLI change fails CI rather than a user's install.

### Changed

- **Two of the four dispatch-worktree hook commands do less work per event (#2229):** `cw signal-stop` no longer takes the per-worktree lock and rewrites `cw-context.json` when `agent_spawn_stamp` is already `{unresolved_count: 0}` (`last_stamped_at` is unread at count 0; an absent, malformed, negative or nonzero stamp still takes the locked clear, and the deferral snapshot still writes every turn because the timestamp is load-bearing above zero), and it scans the headless transcript once instead of twice when the hook `cwd` equals the session's `worktree_path`. `cw guard-busy-wait` returns before parsing `orchestrator.yaml` and `clients.yaml` for a well-formed `run_in_background: true` call, which it allowed regardless. Behavior, hook command strings and ADR-0003 are unchanged. Process start (~250-340 ms per hook, the dominant cost) is untouched; `scripts/measure_hook_cost.py` reproduces the per-hook numbers.

## [1.48.0] - 2026-09-21

### Added

- **`cw review settle`, a ready-to-paste settle payload in every blocking codex review comment, a `contests_adjudication` escape hatch, and a lane-gated claim-match tier for the cross-round finding ledger (#2210):** the #1838 ledger had no production writer and only matched exact normalised text, so a re-worded re-raise of an operator-settled finding re-parked the ticket. `cw review settle` now renders the ticket-postable `REVIEW-FINDING-DISPOSITIONS` marker, and each blocking comment prints one payload per finding whose verbatim `file`/`summary` are the ledger identity. `Finding.contests_adjudication` lets a reviewer knowingly contest a settled finding (honoured on the codex single-pass lane). A same-file claim/symbol match tier ships **off**: it needs `codex_claim_suppression_enabled: true` in `orchestrator.yaml` AND `codex_review_tiers: {claim_suppression: true}` on the lane, and until armed it records each finding it would have suppressed as a `review.finding_claim_shadowed` event. Minting a settle is an audited operator act: `--reason` is mandatory and non-blank, every record carries its actor, a CLI-stamped UTC timestamp, the verbatim summary and the `reviewed_sha` it was raised against, each settled finding emits a `review.finding_settled` event, and the command refuses to run inside a dispatch worker (no bypass flag) so the pipeline cannot settle its own reviewer's findings. The settle section of a blocking comment is capped at 10 payloads / 12,000 characters, with the remainder listed compactly rather than a JSON block truncated mid-structure. **The reader enforces that contract, not just the writer:** a disposition record is applied only when it carries the full provenance set (finding identity, actor, a UTC timestamp, reviewed sha, non-empty reason), and anything short of that is ignored — by the mechanical backstop *and* by the reviewer prompt's "previously adjudicated" block — logged at WARNING, and reported on the review comment under "Disposition records refused (no provenance)". Hand-authoring a `REVIEW-FINDING-DISPOSITIONS` block is unsupported; `cw review settle` is the only supported producer, because it is the only path that records provenance and refuses inside a worker. A marker or queue row written before this change still loads but is no longer applied, so a finding settled under the old shape will re-appear once, with the refusal named on the comment — re-settle it with `cw review settle`. The audit events are now recorded **before** the marker is written, and a failed emit aborts the settle with no marker and a non-zero exit: an audit record with no effect is noise, a durable suppression with no audit record is invisible. **A record that fails provenance is never written into the ledger and never replaces an entry already in it** — the ledger write itself validates first, so a malformed or pasted marker cannot evict a legitimately settled finding; the refusal is logged once at WARNING (ticket and key) and reported on the review comment while the prior entry keeps applying. **The ledger key now binds the verbatim summary** — `file::normalized summary::<sha256 of the exact summary>` — so a finding whose summary differs can no longer drift onto another finding's record: the exact tier matches a byte-identical summary only, and a reworded re-raise is the (default-off, shadowed) claim tier's job. The reviewed sha is deliberately not part of the key, because the reviewer re-raises on later commits; it stays a required field of the record. **Operator-visible:** a record minted before this change (two-part `file::normalized summary` key) is refused as an identity gap and must be re-settled with `cw review settle`. The reviewer prompt and refusal note now build the marker's sentinel from one shared constant. **Review text is untrusted input, and a record is now made by POSITION as well as shape:** the renderer writes model-authored finding text into the very comments the ledger's reader parses on the next round, so a finding whose summary carried a well-formed, fully-provenanced `REVIEW-FINDING-DISPOSITIONS` block minted a durable suppression no operator authored. Two independent layers now sit in front of the provenance checks: every untrusted span the review comment interpolates (summary, file, evidence, consequence, suggested fix, contest claim, reviewer role/detail, debt and refused-record rows) is escaped through the new leaf module `cw.review_markers`, which neutralises both sentinels and the `<!--`/`-->` delimiters visibly (`REVIEW-FINDING\-DISPOSITIONS`) rather than stripping them; and the parser honours a block only where `render_finding_disposition_block` emits it — opening the comment body, under its `## Review Finding Dispositions` title. **Operator-visible:** post the marker `cw review settle --out` renders as its own comment, unedited; a block pasted below a preamble or quoted in a reply is not a record and is not applied. The `### Settle a finding` payload keeps its `file`/`summary` verbatim (they are the ledger key) and is made inert losslessly instead, by JSON-escaping `<`/`>`. **The dispatch-worker refusal now fails CLOSED:** `cw review settle` proceeds only when the nearest `.claude/cw-context.json` reports `headless: false`; a worker, a missing or unreadable context, a missing `headless` key and a non-boolean `headless` all refuse, non-zero, writing no marker, no `--out` file and no event. **Operator-visible:** a plain checkout has no context file, so settle must be run from an interactive `cw` session worktree (or a directory beneath one). `DISPOSITION_SENTINEL`, `SETTLE_SECTION_HEADING`, `VOIDED_SENTINEL` and `RefusedDisposition` moved to `cw.review_markers`, which imports nothing from `cw`, so `cw.codex_review._context._prompt_text` (static prompt text) and `cw.review_findings._models` (the executor-neutral finding contract) no longer pull the disposition ledger in behind one constant apiece. See ADR-0016.

### Changed

- **The injected Stop hook is now guarded in the shell, so a session cw did not spawn no longer pays an interpreter start per turn (#2226):** `cw signal-stop` was already a no-op when no `.claude/cw-context.json` was found, but it started Python and imported `cw.cli` to reach that conclusion — measured at ~250 ms per invocation against ~1.5 ms for the guard. The command cw writes into `<worktree>/.claude/settings.local.json` is now `[ -f '<abs worktree>/.claude/cw-context.json' ] || exit 0; cw signal-stop`: one existence test on the **absolute** path of the context file the same code writes, in front of the unchanged call. cw writes the hook per worktree, so it already knows that path; the guard reads no environment variable and no ambient cwd, and therefore cannot skip a dispatch worker (an earlier revision keyed on `$CLAUDE_PROJECT_DIR` with a hook-cwd fallback, and a worker whose cwd had moved into a detached gate worktree could lose its completion signal — ADR-0003 rejected env vars as the identity channel for the same reason, #133). The path is `shlex.quote`-d. `signal_stop` itself, the three PreToolUse hooks and every ADR-0003 invariant are unchanged, and existing worktrees need no migration (DAEMON spawns self-heal; USER-origin files are never touched). `cw.spawn._HOOK_SETTINGS_TEMPLATE` is replaced by `_build_hook_settings(context_path)` because the Stop command is now per-worktree.
- **`cw dev-queue approve --post-marker` now binds its audit comment to the approved draft's fingerprint (#2194):** the plan-approved marker was a bare `<!-- auto-dev-plan-approved -->` that named no draft, and its dedup keyed on bare presence, so re-approving a changed draft posted nothing new. The marker now embeds the draft fingerprint stamped by #2102 (`<!-- auto-dev-plan-approved: <sha> -->`) and dedup matches the exact fingerprinted string, so a changed draft posts a fresh marker while re-approving the same draft still posts nothing. A missing or malformed fingerprint (anything other than 64 lowercase hex characters) falls back to the bare marker, with a stderr warning in the malformed case that does not echo the value. The marker remains audit-only and is never plan-approval evidence; the README, runbook, session-disposition table, and the Stage 1 comment-provenance rule now say so.

### Added

- **`cw doctor` gains a `stop-hook-scope` check for a Stop hook installed user-level (#2226):** a `cw signal-stop` hook in `~/.claude/settings.json` or `~/.claude/settings.local.json` applies to every Claude session on the machine rather than just cw's worktrees. No cw install path writes one — `scripts/install-skills.sh` touches only `~/.claude/{commands,skills,agents,scripts}` and `cw init` writes only the `Bash(cw:*)` allowlist entry — so the check is detection only, naming the offending file, the `hooks.Stop` coordinates and the exact line to delete. Advisory severity (WARN), so it never changes `cw doctor`'s exit code. A settings file that exists but cannot be read or parsed (invalid UTF-8, malformed JSON, valid JSON that is not an object, an unreadable path) is itself a WARN finding naming the file and the failure class — never a crash out of `cw doctor` — and the other file is still scanned; a missing file is silent.

### Fixed

- **`/prep-pr` `detect-gates` now returns exactly the gates a `CLAUDE.md` bash block defines, not prose bullets and ecosystem defaults on top (#2187, #1867):** run against this repo it returned 11 gates instead of the 9 `## Quality Gates` lists CI enforces — the prose bullet ``No suppressions (`# noqa`, `# type: ignore`) without explicit user approval`` parsed as a gate named ``No suppressions (`# noqa`, `# type``, and the ecosystem default `ruff-format` (`uv run ruff format --check .`, the #1867 gate) was never overridden because the block's own gate was named `ruff`. Three changes in `.claude/scripts/prep_pr_state.py`: a bullet is a gate only when the text before the first `": "` is a single identifier-like token with a non-empty command (a command wrapped in one backtick pair is unwrapped), so prose bullets are ignored; a bash block that yields at least one gate is now authoritative and drops the ecosystem defaults instead of name-matching them (`detected_from` is then `["CLAUDE.md"]`; an empty or unclosed block still falls back to the defaults, and a bullet-only `CLAUDE.md` still overrides defaults by name); and gates that share an executable are named `<tool>-<qualifier>` from the subcommand or `-m` marker — `ruff-check`, `ruff-format`, `pytest-not-integration`, `pytest-integration` — so the two pytest gates and the two ruff gates no longer collide (non-colliding gates such as `mypy`, `pre-commit` and `diff-cover` keep their names). `gate-timeout <name>` now resolves by longest hyphen-delimited prefix, so `pytest-integration` still gets the `pytest` ceiling. A new test pins the repo's own nine-gate list. **Behavior change:** `/prep-pr` no longer auto-fixes format failures for repos whose gates come from a `CLAUDE.md` bash block — the bash block has no autofix syntax and the ecosystem `ruff-format` default (which carried `uv run ruff format .`) is now dropped. Autofix is only available for bullet-declared gates whose name is not also a bash-block gate; block gates such as `ruff-format` are fixed manually or by the `/prep-pr` Step 7 fix loop. `.claude/commands/prep-pr.md` documents the new rules and drops the stale "8 quality gates" / shared-`pytest`-name limitation text.
- **`cw doctor` no longer crashes on an unreadable `~/.claude/settings.json` (#2226):** `_check_bypass_disclaimer` caught only `FileNotFoundError` and `json.JSONDecodeError`, so a settings file with invalid UTF-8 (`UnicodeDecodeError`), an unreadable path such as a directory or a permission error (`OSError`), or valid JSON that is not an object (`AttributeError` on `.get`) raised out of `run_doctor` before any later check — including `stop-hook-scope`, which exists to diagnose exactly a broken install — could print. The crash predates #2226 and was surfaced by it. Every doctor check that reads a user-level settings file (`bypass-disclaimer`, `stop-hook-scope`) now goes through one shared `cw.doctor._shared._read_settings`, which returns a `SettingsReadFailure` (a short failure-class label, never exception text) instead of raising; each check turns that into a WARN naming the file and the failure class, and `run_doctor` reports every other check. A missing file is unchanged: `bypass-disclaimer` notes it, `stop-hook-scope` stays silent. A top-level JSON value that is not an object is now a WARN for `stop-hook-scope` too (it previously read as "no Stop hook").

## [1.47.0] - 2026-09-20

### Added

- **A headless Stop hook that fires after a park comment but with no sentinel now parks the row instead of leaving it RUNNING until the liveness ladder finds it (#2135):** a worker that posted its park/blocker comment to the tracker and then stopped without emitting an `AUTO_DEV_RESULT` left its dev-queue row `RUNNING` — holding a lane slot — until the 45-minute staleness bucket paged. The evidence is now the worker's own **recorded claim**, not an inference: a new `cw signal-park` command, run once from the session worktree root after the park comment has posted, writes a `park_comment_marker` (ticket id, the RUNNING row's stage, cw session id, UTC `posted_at`) into `.claude/cw-context.json`. `cw signal-stop` parks the row when that marker covers the current session, ticket and row stage, the Stop fired with no pending background tasks and no sentinel, and no `AUTO_DEV_RESULT` framing text — not even an unpaired open marker — appears in the transcript at or after `posted_at`. On that conjunction the row moves `RUNNING → BLOCKED_ON_USER` with the `stopped_without_sentinel` disposition, charging no `unproductive_attempts`, and emits a `task.transition` plus a `session.needs_attention`. Evidence-driven, never a timer (ADR-0014): the session is left ACTIVE and the worker is not stopped, so a late sentinel still rescues the row (#918), `posted_at` is never compared to a wall clock (its only non-audit use is as an ordering pivot that can *suppress* a park, never cause one), and the disposition is deliberately outside concierge's false-park requeue set. The accompanying liveness change is signal-only — the sweep's recurring `session_unresponsive` distress fire is withheld for a row in exactly this state whose `session_id` matches the session, since it already paged once. cw never reads the tracker, so the evidence is tracker-agnostic (GitHub and Linear alike), and the +530-line transcript shell parser the first cut of this feature added is deleted. **The CONSUMER ships dark:** the park is gated by `park_on_abandoned_exit_enabled` in `orchestrator.yaml` (default `false`) plus a per-lane / per-ticket `park_on_abandoned_exit` map whose floor is `false`; with the master switch off a sentinel-less Stop defers exactly as before and the marker is not even read. **The PRODUCER is not gated:** `cw signal-park`, the plan-stage stamp step (step 3a of `.claude/commands/auto-dev-plan-appendix.md` and its pointer in `auto-dev-plan.md`) and the *Park-comment stamp rule* section of `auto-dev.md` are live for every dispatched plan-stage worker at merge, whatever the flag says. That is safe because the stamp is carved out of the Tool-Use Denial Exit: a denied, non-zero, unknown-command (version-skew) or `park marker NOT recorded` call is ignored and the worker emits its original sentinel unchanged. The plan stage's consolidated park is the one wired site — where the #2135 repro lives, covering `ambiguities_pending_resolution`, `premises_pending_verification` and `plan_pending_approval`; the impl and review stages are #2228. Arming the consumer is an operator action — see `config/CONFIG_REFERENCE.md`'s *Abandoned-Exit Park Enablement*. The gate is fail-closed and cheap: the Stop hook checks the `RUNNING` dev-queue row before touching config, memoizes the resolved config per `(client, lane)`, and treats a config load failure, a missing `orchestrator.yaml` (never created by the gate), an unreadable `dev_queue.json`, an unknown client, a lane the client never declares (checked *ahead* of the per-ticket override, which could otherwise open an unarmed lane) and an absent lane entry all as disabled — one WARNING with the names and error class, nothing raised out of the hook.
- **`task_already_terminal` is now consumed at all three reconcile-driven completion sites, not just the Stop-hook (#2140):** `_apply_sentinel_to_task`'s `task_already_terminal` outcome flag (from #1692) previously completed only the Stop-hook's own session when a dev-queue task was raced to a genuinely terminal status by a concurrent caller before the lookup ran; `cw.reconcile.idle._mutations`, `cw.reconcile.phantom._mutations`, and the LOCAL-DAEMON git-harvest reaper in `cw.reconcile.local` treated the same signal as an ordinary stage-mismatch refusal, silently orphaning the session (or, in the git-harvest case, re-synthesizing the same harvest sentinel via a real git/opencode subprocess call on every subsequent tick). All three now route the completion through `emit_result_on()` instead, mirroring the Stop-hook's carve-out so a foreign authority's already-door-written result is never clobbered.
- **Plan approval is now bound to the exact draft fingerprint that was approved (#2102):** a resumed Large-scope plan's approval evidence previously matched against whatever draft was live at check time, so an operator's approval of one draft revision could be read as covering a later, unreviewed one. `cw.models` now defines the two fingerprint wire keys (`plan_draft_fingerprint`, `plan_approved_fingerprint`) once, threaded through the sentinel, session, dev-queue, and worker context so approval evidence is bound to the specific draft it was given for; `plan_approved_fingerprint` is reported only when the call actually stamped it.
- **Adds the `review_artifacts_stale` dispatch gate, a seventh REVIEW-scoped gate (#2123):** a ticket whose sentinel reports a review block that does not cover the worktree's live HEAD now parks `BLOCKED_ON_USER/review_artifacts_stale` instead of advancing. `Review.reviewed_sha` is threaded from all three executors (Codex and Claude-native via `consolidate_verdict`, OpenCode from its own fix-loop tail) to the sentinel, and the gate compares it against the branch's live HEAD, failing closed on a missing/non-string sha or an unmeasurable worktree so a producer that forgets the stamp parks rather than bypassing the gate.

- **`cw dev-queue tasks` now flags a RUNNING row whose session id no longer resolves to a live worker, via a new `TicketTask.advisory_note` (#1762):** `TicketTask.session_id` is cw's own `Session.id`, a different namespace from the daemon roster's short id (`Session.surface_ref`) and the transcript filename (`Session.claude_session_id`), so comparing them by eye reads as a mismatch even on a healthy ticket. Each reconcile tick now re-derives the mismatch through the same three-hop chain `cw dev-queue wait` already used (extracted to `resolve_session_liveness_for_task`), writes a `?session_mismatch` token to `advisory_note`, and renders it in the REASON column whenever `blocked_reason` is unset. The note is cleared by every `transition_task_status` call. Adds dev-queue schema v37 (`advisory_note` backfilled to `None`); `ARCHITECTURE.md` documents the three namespaces.

### Fixed

- **Dispatch now auto-advances a PLAN-stage ticket straight to IMPL when a signed-off plan is already on disk, instead of re-running the whole planning pass (#1286):** the only check for "does this ticket already have an approved plan?" (`_impl_bypass_plan_available`) sat behind the manual `cw dev-queue requeue --stage impl` command, so every automatic re-entry at `Stage.PLAN` (a fresh `cw dev-queue add`, or an ordinary same-stage requeue) re-verified the same plan from scratch and exited, over and over. `_spawn_claimed_task` now runs the check just before building the executor prompt, using a new local-only mode (`allow_tracker_fallback=False`) so dispatch never makes a tracker call, and advances the stored row PLAN to IMPL under `dev_queue_lock()` through the shared `_advance_stage` helper (also used by the manual requeue path), emitting `TASK_STAGE_CHANGED`. The bypass is skipped when the row was deliberately regressed into PLAN (`requeue --stage plan --regress`) or when the lane's resolved pipeline has no IMPL stage (new `resolve_pipeline_stages`, sharing `_lane_pipeline` with `resolve_executor_config`), and its locked re-find of the stored row is disambiguated by `created_at` so duplicate RUNNING rows for one ticket cannot advance the wrong one.
- **`cw statusline render` no longer reads "not hydrated yet" as "nothing needs you" (#1672):** a task that has shipped or parked with a PR URL but has not yet been observed by the `cw.pr_hydrate` pass (`pr_state` is `None`) contributed nothing to the segment, so a PR whose CI had just gone red rendered no `!N` until hydration caught up. The segment now appends a distinct `?N` count for such tasks (`client-a/impl 2▶ 1⧗ !1 ?2`), suppressed at zero exactly like `!N`. The R5 literals for `PAUSED`, `▶`, `⧗`, `!` are byte-identical for hydrated tasks. Tasks with no `pr_url` (nothing to hydrate) never show `?`. The predicate reuses `cw.pr_hydrate._is_candidate`, so it tracks whatever the hydrator would fetch. `cw dev-queue status`/`tasks` `NEEDS_ATTN` and the render path's R1 no-network guarantee are unchanged. Residuals: a stale but non-None `pr_state` still renders as of its last hydration, and a PR the hydrator can never fetch (deleted PR, unreachable repo, unparsable `pr_url`, dispatch loop not running) keeps showing `?N` until the row is pruned.
- **A phantom session whose `last_result` already carries a terminal sentinel is now completed instead of skipped forever (#1762):** `_detect_phantom_candidates` bypassed any phantom with a terminal-shaped `last_result` on every tick (#536), but `session.status` only flips to `COMPLETED` in the Stop hook, which a crashed daemon never reaches, so the owning dev-queue row stayed `RUNNING` with no recovery path under any `reap_policy`. The staged result is now reconstructed (`cw.result.reconstruct_staged_sentinel`, shared with the Stop hook) and routed through the existing `ROUTE_EMITTED_SENTINEL` action, which is constructive completion and so is not gated by `reap_policy`; a `last_result` that reconstructs into nothing falls through to the ordinary crash pipeline. The `routed_sentinel is None or salvage_csid is None` guard duplicated between the phantom and idle mutation helpers is now one shared `_resolve_routed_sentinel`, loosened once to tolerate a `None` csid.
- **The Codex review backend's `consolidate_verdict` call now stamps `AcceptedFinding.in_plan_scope` instead of leaving it permanently `None` (#2112):** `synthesize_codex_review_result` never derived `planned_files` for the Codex path, so every accepted finding's plan-scope flag stayed unset regardless of whether the finding actually fell inside or outside the ticket's plan. It now loads `.cw/plan.md` via the same `_load_ticket_context` reader prompt assembly already uses and parses its `## Files Modified` manifest with `parse_plan_files_modified`, threading the result into `consolidate_verdict`; `planned_files` stays `None` when `.cw/plan.md` is absent, matching pre-fix output byte-for-byte on that path.
- **The CodexExecutor review path no longer destroys degraded-reviewer rationale or leaves `agent_health_summary` empty (#2094):** every reviewer's parsed document is now persisted to the diagnostics bundle on every run (`ok`/`degraded`/`failed`), not just on failure, so a degraded reviewer's stated reason survives the scratch-dir cleanup. `synthesize_codex_review_result`'s clean stage_complete path now populates `AutoDevResult.friction_highlights` (one line per non-`"ok"` document plus a diagnostics pointer) and `Health.agent_health_summary` (one entry per document), so a `review_health_gate` park is no longer forensically empty.
- **`dispatch_fix_agent`'s HEAD verification now resolves the branch's remote ref via its configured upstream (`@{u}`) instead of guessing `origin/<branch>` (#2145):** the guessed name silently diverges from reality whenever a branch was pushed under one name and later checked out locally under another, so the HEAD-landed-correctly check could compare against the wrong SHA. The new `_resolve_remote_ref` helper prefers the checked-out branch's upstream, falling back to `origin/<branch>` only once confirmed to actually resolve; an unresolvable ref now raises a `CwError` naming both the attempted upstream and the `origin/<branch>` fallback instead of dispatching against unverified branch state.
- **Dispatch now backs off until the usage-limit reset time Claude names, per client, falling back to `usage_limit_backoff_seconds` only when that time is absent or unparseable (#1409):** the spawn-time `UsageLimitError` path discarded the `· resets <time>` fragment entirely, so every usage limit produced the same flat one-hour window — resuming too early against a weekly limit (re-hitting it, and charging `unproductive_attempts` on each re-hit) and too late against a limit that lifts in minutes. A new `parse_usage_limit_reset` in `cw.exceptions` resolves the fragment beside `USAGE_LIMIT_RE` (which is unchanged, so detection stays byte-identical), `native_daemon` parses it once from the raw subprocess text and carries it on `UsageLimitError.reset_at`, and the loop's new `_resolve_usage_limited_until` uses it only when it is aware, strictly future, and within 7 days. **The back-off window is now keyed by client name, not fleet-wide.** `dispatch_state.json`'s `usage_limited_until` changes from a single ISO string to a `{client: deadline}` mapping, and a tick skips only the clients whose own window is still open; the rest dispatch normally. That scope change is what makes a real parsed reset safe to honour — written into the old scalar, a weekly limit one client hit would have parked the entire fleet for hours instead of leaking one retry per hour. A pre-upgrade scalar found on disk is dropped rather than fanned out (at most one tick of early resumption, then the limit re-arms under the right client's name), and a transcript-derived (reconcile) limit, which names no client, still arms every known client on the flat window. **New event `dispatch.usage_limit_armed`** fires once per client whose window opens, carrying `client`, `until`, and whether the deadline came from a parsed reset or the flat fallback — the set-side counterpart to `dispatch.usage_limit_cleared`, which only ever fired on the way out. See `docs/events.md`. **The real `claude --bg` spawn-time wording is unverified against a captured message** — the recognised forms derive from interactive-transcript wording — so the raw spawn-time text is now logged once per raise at WARNING (secret-scrubbed and capped at 4000 characters via `executor_diagnostics.redact`/`_bounded`) to provide that sample, and any text that does not resolve keeps today's flat behavior exactly. A weekday form naming today at a time that has already passed also falls back to the flat window rather than producing a zero-length one, which would re-claim and re-revert the task every tick until the attempt ceiling parked it. The host timezone is resolved with its DST rules (`TZ`, then `/etc/localtime`), not flattened to today's fixed offset, so a reset on the far side of a transition is not an hour off; an ambiguous fall-back wall clock resolves to the later of its two instants.
- **The liveness sweep's operator distress signal now names an orphaned permission prompt instead of folding it into the generic `session_unresponsive` reason (#1482):** the signal could not previously distinguish a session legitimately waiting on something external from one stuck behind an unanswerable interactive tool prompt (e.g. `Bash`). It now scans the transcript tail for an unresolved, non-subagent tool_use — deliberately excluding `Agent`/`Task` per #1969 — and, when found, fires a `dangling_tool_use` `session.needs_attention` naming the tool and a redacted command snippet. Signal-only, per ADR-0014: nothing is disposed.

## [1.46.0] - 2026-09-14

### Added

- **The read-only-sandbox degraded carve-out now covers Code Quality Reviewer and SysAdmin Reviewer, not just Test Reviewer (#2174):** codex review's sandbox is unconditionally read-only for every reviewer role, so Code Quality Reviewer and SysAdmin Reviewer — whose rubrics require running the repo's configured lint/quality gates — self-reported `status="degraded"` on every ticket for a reason unrelated to the diff, same as Test Reviewer's inability to run pytest. `_TEST_REVIEWER_ROLE` becomes `_READ_ONLY_SANDBOX_EXEMPT_ROLES`, a `frozenset` of all three roles, so `_derive_health` mutes the structurally-forced "degraded" signal for all of them instead of only Test Reviewer.
- **Codex review stages can pin reasoning effort (#1711):** `StageExecutorConfig` gains `reasoning_effort` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`), emitted as `-c model_reasoning_effort=<value>` on every codex reviewer, fix-cycle, and re-review invocation, so review depth no longer silently follows the operator's personal `~/.codex/config.toml`. It defaults to `high` (an explicit `null` unpins it), an unknown level fails config load, and setting a level on a non-codex backend is a config error. A parked fix-cycle failure's diagnostics bundle now records the effort pin that actually ran. **Operator-visible behavior change:** a `backend: codex` stage that sets no `reasoning_effort` now runs at `high` instead of inheriting codex's own configured level; set it explicitly on the lane (e.g. `max`) to go higher. This is the effort-pin slice of #1711 only; the lean reviewer profile and benchmark remain open there.
- **Reconcile's dirty-worktree breadcrumbs now carry the underlying reason, not just a bare path (#2118):** `_worktree_dirty_reason_by_path` (built on `worktree.unsaved_work_reason`) threads the specific reason through both dirty-worktree producers — the dev-queue revert backstop's breadcrumb now reads `"<worktree path>: <reason>"` instead of the bare path, and the phantom sweep's `ReapCandidate`/`session.phantom_reverted` payload carries `worktree_dirty_reason` alongside the existing boolean `worktree_dirty`. `_worktree_dirty_by_path` becomes a thin boolean view over the new reason-carrying function, mirroring the `unsaved_work_reason`/`worktree_has_unsaved_work` split #2114 established in `cw.worktree`.

### Changed

- **`cw pr-channel proxy --client-id <client>` now forwards only that client's repo's PR events, and fails closed when the repo cannot be resolved (#2146):** one `cw pr-channel serve` process serves every client, and the proxy's `--client-id` had only ever been a replay-cursor identity — `filter_by_client=False` was set explicitly on the pr channel because a PR event has no top-level `client` field to match against — so every subscribed session received every repo's events. `ChannelProxyConfig` gains a `filter_by_repo`/`resolve_repo` pair (a repo axis independent of the existing client-payload axis, following the `build_meta`/`always_relay` per-channel-callable shape), and the pr channel resolves a client to an `owner/repo` slug through the `load_clients` → `_client_cwd`/`_is_dangling_client` → `_resolve_repo_slug` composition `reconcile/stale_dispatch_watch.py` already uses. Scoping is by repo rather than ticket because `PREventRequest` carries no lane or ticket identity and adding one would be a server-side schema change. **Operator-visible behavior change:** because a filter whose purpose is cross-tenant isolation must not silently degrade to broadcast, resolution failure now forwards *nothing* for that client rather than everything — an existing `--client-id` caller whose client is missing from a populated `clients.yaml`, or whose workspace has no parseable GitHub `origin` remote, will see zero events instead of the previous unfiltered stream. The failure is surfaced twice, never silently: a `logger.error` naming the client and the specific resolution step that failed, and one `notifications/message` at level `error` (`event: repo_resolution_failed`) on the subscribed session. The new `--all-repos` flag skips repo resolution entirely and is the only supported path to an intentionally unfiltered stream; omitting `--client-id` remains unfiltered as before, since no filtering was requested there. Codified as ARCHITECTURE.md §7 principle 12 so the rule binds future isolation filters, not just this one.

### Fixed

- **The fix-dispatch loop no longer spawns an uncorrelated fix agent for a row that reverted out of RUNNING mid-handoff (#2142):** the review→fix-agent async handoff writes `task.pending_fix_dispatch` and leaves the row `RUNNING` by design, but an unrelated non-sentinel `RUNNING→PENDING` revert (crash/phantom/stall/salvage) could fire on that row before the handoff was consumed. The next reconcile tick then dispatched the fix agent unconditionally, with no `task.status` check — and since `dispatch_fix_agent` passes no `task=` kwarg, the resulting session correlated to no row at all: it inflated `dispatch/tick.py`'s session-based `running_count` (feeding `cap_full`) while no task-row occupancy metric ever counted it, so a client could sit at `running=2/2 cap_full` beside a single RUNNING row and admit nothing. `_build_dispatch_jobs` now guards on `task.status != RUNNING` before building a dispatch job and drops the stale handoff instead of spawning, clearing `pending_fix_dispatch` so `claim.py`'s ordinary reclaim can pick the row back up. The guard is `!= RUNNING` rather than `== PENDING`: a row parked `BLOCKED_ON_USER` under an unconsumed handoff is the same hazard. Dropping a handoff is never silent — it emits a `STAGE_ERRORED` + `SESSION_NEEDS_ATTENTION` pair (`error_kind`/`paused_status` `fix_dispatch_stale_row`, distinct from `fix_dispatch_failed` because nothing was attempted and nothing failed). The drop is two-phase: the lock only identifies a stale handoff, the audit pair is emitted per-candidate after the lock releases (no event I/O held under `dev_queue_lock()`), and a second, separate lock acquisition clears the handoff only if the row still carries that exact, unchanged handoff. A candidate whose event emission fails is logged and left in place for the next tick to re-detect and re-page — it does not abort any other candidate's drop or dispatch in the same tick — and a row reclaimed or re-armed with a new handoff while the lock was released wins the race: its handoff is never clawed back. `cw dev-queue status` additionally annotates a per-client divergence between the tick's session-based `running` count and the task-row `RUNNING` count (`[ORPHAN? — …]`, reporting only, never changes admission), so this shape is visible without running `cw doctor` directly. The two `cw doctor` wedge classes originally drafted alongside this fix — `wedge/orphan-active-pending-row` and `wedge/fix-dispatch-running-stale` — are deliberately **not** in this change; they feed the destructive `cw doctor --reap` path and their design moved to #2173. A row already built into a dispatch job in the same tick could still revert `RUNNING→PENDING` during the stale-handoff drop's own unlocked emission window, since the built jobs themselves were never re-checked after that window closed — `_act_on_pending_fix_dispatches` now re-validates every built job against the same RUNNING/`fix_dispatch_session_id` predicate (extracted as `_job_still_valid`, shared with `_build_dispatch_jobs`) under one fresh lock acquisition immediately before dispatch, dropping any job whose row no longer qualifies rather than spawning the same uncorrelated-session hazard a tick later than the original guard closed it. That re-validation only checked `status`/`fix_dispatch_session_id`, though: a row that left and re-entered `RUNNING` at a *different* pipeline stage during the same unlocked window (reverted, then re-claimed for a later stage) still passed, so a fix agent built for its old stage could still spawn against it — `_job_still_valid` now also takes the job's `stage`, captured on the row at build time, and requires the row's current `stage` to still match; `_build_dispatch_jobs` captures it, `_revalidate_dispatch_jobs` compares against it.

- **A resumed plan draft's stale round cap now resets on a genuine tracker-state change, gated to operator activity only, and the fingerprint no longer competes with the settlement-marker line for the same bookkeeping slot (#2154, closes #2160):** the plan-stage round cap (`<!-- plan-stage-scan-round: N -->`, cap 2) persisted across dispatches with no way to tell "still stuck" from "operator answered, round N should reset" apart, so a ticket that converged could still hard-park `ambiguity_scan_unconverged` on the next round purely from stale bookkeeping. The cap check now persists a `<!-- plan-stage-last-evaluated: ... -->` fingerprint — exactly two components, `operator_comment` (the id of the newest live-fetched comment that survives the *Comment provenance rule*, or `none`) and `body_sha` (a SHA-256 of the live-fetched issue body, over the raw string) — alongside the round counter, and resets `N` to 0 whenever either component diverges from what was last persisted: a new (non-agent-authored) operator comment, or a body edit. The fingerprint deliberately never derives from the issue's raw `updated_at`/`updatedAt`, which changes on every comment including this pipeline's own park comment and would reset the cap every round. `operator_comment` is gated by the existing *Comment provenance rule* (#2097), cited by name rather than restated: an agent-authored comment never becomes `operator_comment`, however recently it was posted, so the pipeline's own prior park comment can never read as a tracker-state delta. The bookkeeping-line order is explicit and non-competing across every reader: round counter first, the fingerprint line second when present, settlement markers after both. The cap check's `blocker.details` now names the fingerprint evaluated — the `operator_comment` id and the `body_sha` — closing #2160's ask. `resolution_consumed`/`resolution_evidence` (#1896) remain scoped to exactly the three Step 4c EXIT bullets, unchanged — the Pre-branch integrity checks' cap-check and stub-check hard-exits are never eligible carriers for these two keys, since widening that scope would let a round that merely reset its own cap read as productive to `cw.dispatch.productivity`'s crashloop ceiling (#1750). Every `.cw/plan-draft.md` rewrite site now carries forward its bookkeeping lines per one shared draft-rewrite rule.
- **`/cw-smoke-test`'s preflight checker now resolves the repo/tracker from `--client` instead of hardwiring `mattwwarren/claude-workspace` (#2158):** `preflight.py` defaulted `--repo` to this repo's slug and always climbed to this repo's own root for `_resolve_tracker`/`_check_agents`, regardless of `--client` — so for any other client, 4 of the 5 checks silently evaluated the wrong repo. `--client` now resolves a filesystem repo root via `clients.yaml` (mirroring `cw doctor`'s per-client resolution), derives the tracker and GitHub `owner/repo` slug from that root, and `--repo` becomes an explicit override rather than a default. A `--client` naming a client absent from a populated `clients.yaml`, or a `clients.yaml` that fails to load or validate, now fails loudly with a `client_repo_resolved` hard check instead of silently falling back to the default repo or crashing with a traceback. `cw.config.load_clients()` itself now validates `clients.yaml`'s shape before using it, rather than crashing with `AttributeError`/`TypeError` on a malformed-but-syntactically-valid document: a non-mapping top-level document, a non-mapping `clients:` value, a non-mapping client entry, or a non-string client key now all raise `ConfigValidationError` naming the offending key/type, closing the root cause behind three rounds of preflight-side exception handling for this ticket. **Operator-visible behavior change:** a top-level YAML list in `clients.yaml`, previously read silently as "no clients configured," now raises `ConfigValidationError` instead.
- **The fix-dispatch loop no longer fails to resolve its parent session for a same-cycle REVIEW handoff (#2149):** `spawn_create_impl` and the fix-agent's live-session guard both resolved `parent=` via `find_by_name_or_id`, which only matches against the hot `sessions.json` snapshot — so any `parent=` that was a `claude_session_id`, or one that had aged into the archive, raised "Parent session not found," a case a same-cycle REVIEW session's `requested_by_session_id` hits routinely. Both call sites, plus `dispatch_fix_agent`, now resolve through `session_retention.find_session_by_id` (hot-then-archived, id-or-claude-id); `dispatch_fix_agent` additionally treats a fully unresolvable parent as non-fatal, spawning anyway with `parent=None` and a friction note prepended to the prompt rather than dropping the fix-loop handoff entirely.
- **`review_monitor.py` invocations no longer depend on the file's own shebang being executable on the host (#2144):** `prep_pr_finalize.py` and `src/cw/orchestrate.py`'s `_invoke_review_monitor_complete()` both exec'd `review_monitor.py` by raw path, so a non-executable file or a stale/foreign shebang line failed the call outright — in `orchestrate.py`'s case, silently swallowed into a `logger.warning` during PR-merge cleanup. Both call sites now invoke the script via `sys.executable <path> ...` instead of executing it directly, which is immune to the file's shebang entirely; `review_monitor.py`'s own shebang is also switched to the portable `#!/usr/bin/env python3` form for any remaining direct-exec path. Regression tests cover both invocation sites.

## [1.45.8] - 2026-09-05

### Fixed

- **A DAEMON session raced to terminal by a concurrent caller no longer leaks until the wall-clock reaper notices (#1692):** `_apply_sentinel_to_task`'s lookup-miss branch reported `routed=False` for a same-ticket/session task already landed terminal by a concurrent caller (most plausibly a reconcile sweep salvaging the same emitted sentinel), and the Stop-hook call site treated every `routed=False` the same as a #1031 stage-mismatch refusal — bailing out and leaving the session's `SESSION_COMPLETED` transition (and its DAEMON worker) orphaned. `SentinelRouteOutcome` and `_HeadlessResolution` now carry a `task_already_terminal` flag distinguishing this race from a stage mismatch, wired up at the Stop-hook call site only (the identical race at the three reconcile-driven call sites is tracked separately in #2140): the task row stays untouched, but the session now completes and its worker is stopped. A new `sentinel.race_miss` event records the race for forensic traceability, modeled on the existing `sentinel.stage_mismatch` event.
- **`cw doctor` now detects an ACTIVE daemon session stuck roster-present with no terminal sentinel (#2078):** `signal_stop()`'s `background_tasks` defer can permanently stall for a plain (non-headless) DAEMON spawn when the harness's "next Stop hook re-fires" contract doesn't hold for one turn, so nothing completes the session and it never leaves `roster.json` — a case `compute_drift`'s existing phantom check missed entirely, since that check is gated on the session being *absent* from the roster and it never goes absent here. The new `wedge/active-daemon-stale-no-sentinel` class is the roster-present mirror of that check, reusing the exact evidence `reconcile/liveness.py`'s distress computation already gathers (no terminal sentinel, a transcript stale past the top liveness bucket, no outstanding subagent spawn still within its await deadline) and the canonical `_classify_liveness_bucket` for its staleness threshold — so it honors per-stage floor overrides and degraded `liveness_buckets_minutes` configs the same way reconcile's own liveness sweep does, rather than re-deriving a threshold that could diverge and misfire against this class's destructive `--reap` path. `--reap`'s `SESSION_REAP_AUTHORIZED` audit event now threads the specific wedge class through as `proposed_action`, so a post-hoc investigator can tell which of the two reaped classes fired instead of seeing one bare session-id list.
- **`cw pr-channel serve`, `cw queue-channel serve`, and the operator channel no longer crash every SSE subscriber with `TypeError: 'typing.Union' object is not callable`, and the channel proxies no longer fail on `.root` when a relayed event arrives:** the `[mcp]` extra's floor was `mcp>=1.27.1` with no ceiling, so `uv tool install` resolved `mcp` 2.x while `uv.lock` (and therefore CI) stayed on 1.27.1. In 2.x `JSONRPCMessage` is a plain `Union` alias rather than a `RootModel`, so the `_drain` closures' `JSONRPCMessage(notification)` call raised on the first queued notification and `extract_payload`'s `session_msg.message.root` would have raised `AttributeError` on the proxy side. The four producers now hand the `JSONRPCNotification` to `SessionMessage` directly, `extract_payload` reads `session_msg.message` itself, the `Server` annotations drop the removed second type parameter, and the extra is constrained to `mcp>=2.1.1,<3` with `uv.lock` regenerated to match, so the version CI tests is the version the operator's tool install runs and the next major cannot slip in through an unbounded floor again. The three servers' hand-rolled `_drain` notification construction, previously `pragma: no cover` in triplicate, is consolidated into a covered `build_server_notification` helper in `_events_channel_base`, so the exact shape that crashed now has an executed test.

## [1.45.7] - 2026-09-04

### Fixed

- **The Codex review backend no longer loses a Linear-tracked ticket's review verdict to a `gh issue comment` that can only fail, and every verdict now leaves a durable copy in the worktree (#2095):** `_post_review_comment` posted the rendered Stage-3 verdict via `gh` unconditionally, so on a Linear client every post died with `invalid issue format` and was swallowed into a log line — combined with #2094 the review stage could leave zero record of what it concluded. The daemon cannot post to Linear at all (ADR-0013 keeps cw's only programmatic tracker client GitHub-only), so the verdict is now first written to `.claude/review-verdict.md` in the ticket's worktree, unconditionally and before any post is attempted; then, when the client's tracker is positively known to be non-GitHub, the `gh` call is skipped and a WARNING names the tracker and the artifact path instead of pretending to post. GitHub-tracked and unresolvable-tracker clients post exactly as before.
- **A clean, fully-pushed worktree is no longer parked `dirty_worktree` because its branch happens to track the default branch (#2114):** the unpushed-commit half of `worktree_has_unsaved_work` trusted whatever `@{u}` was configured, and when that was `origin/<default_branch>` the `git log @{u}..HEAD` it ran counted every commit the feature branch contains as unpushed — a static condition, so the stale-worktree guard in dispatch re-parked the same clean ticket on every claim (one ticket eight times in a row), each park burning an attempt and holding a lane slot until an operator hand-set the upstream. The base-ref ladder now starts with `origin/<checked-out branch>` whenever that ref exists (`rev-parse --verify` answers "is this branch pushed" exactly, independent of tracking configuration) and only falls back to `@{u}`, `origin/<default_branch>`, then the local default branch when the branch has no remote counterpart; `worktree_gc`'s mirror of the predicate gets the same level. The park breadcrumb now names which predicate fired, the base ref it measured against, and the count (`<path>: 14 commit(s) ahead of origin/main and no origin/<branch> ref ... (cannot prove they are pushed)` / `2 uncommitted path(s)`) via a new `unsaved_work_reason`, so `dirty_worktree` on a visibly clean tree points straight at the predicate instead of at `git status`. Two adjacent edges found while fixing it: the pre-spawn `dirty_worktree` park (and the codex capability gate's park, same shape) no longer charges `unproductive_attempts` — no session ever ran for that claim, and charging it ratcheted a re-derived park toward `attempt_cap_blocked` in ten cycles, the same reasoning `_park_stale_dispatch_gate` already applied; and `cw doctor --reap` no longer classifies a `dirty_worktree` park as a dead-session wedge and reverts it to PENDING, which just re-claimed the same tree and re-parked it.

## [1.45.6] - 2026-09-04

### Fixed

- **A review finding whose `evidence` quote does not match its declared diff window is now adjudicated on its merits instead of being discarded as `evidence_not_in_diff` (#2099):** over a single ticket that rejection threw away correct findings at least four times, twice hiding a live production bug — the reviewer's claim was right, only its quote was stale. The round-3 root cause was a `PostToolUse` formatter hook rewriting the file after the reviewer authored its quote, so the quote and the diff carried the *same* code, re-wrapped: a comparison that runs line for line matches nothing. Two changes, and both are additive. First, `_reconcile_evidence_window`'s phase 1 and `_content_rescue_anchor` gain a last-resort reflow-tolerant stage — whitespace runs (newlines included) collapse to a single space, spaces immediately inside a bracket are dropped, and black's magic trailing comma before a closing bracket is dropped — applied identically to both sides only after every existing check has already failed, so everything that matched before still matches and content genuinely absent from the diff still misses (whitespace collapses to one space, never to none, so two tokens can never fuse). `_content_rescue_anchor` additionally gains a content-sized window search, since its line-count-sized windows are blind to a quote the diff wraps across a different number of lines. Second, and this is what actually closes the ticket: `evidence_not_in_diff` joins `unanchored` (#1632) and `line_anchor_degraded` (#2081) in `_ADJUDICATION_ROUTED_REASONS`, so a finding that still misses reaches `.accepted` with `Finding.anchor_degraded` set and a new `anchor_degraded_reason` naming the reason — keeping its line endpoints, which unlike #2081's routing did verify. Such a MUST_FIX now blocks and is adjudicated rather than parking the run through #1714's `rejected_must_fix` signal, and `/auto-dev-review` tells the coordinating session to re-anchor it from the finding's text and bucket-sort it like any other; a MUST_FIX it genuinely cannot locate goes to REJECT with a rationale quoting the unmatched evidence, so the claim is recorded in `ADJUDICATIONS` rather than lost. #1714's `review_blocked` exit is unchanged for the reasons that stay mechanically rejected (`schema_invalid`, `unknown_file`, `line_reference_out_of_range`, ...), the verdict comment annotates the two routings distinctly, and reviewers are now told to quote the inlined diff and never the on-disk file — the #2087 shared-worktree hazard on the evidence axis.
- **`auto_fix_ci` no longer mints a duplicate dev-queue row when it re-dispatches a ticket whose row is already terminal, and the resulting stuck `terminal_sibling` parks now have a way out (#2100):** when the PR watcher's `auto_fix_ci` recipe fired on a ticket whose queue row had already reached COMPLETED (or CANCELLED/FAILED), it called `add_ticket` for a fresh PLAN-stage row — `add_ticket`'s dedup guard is stage-scoped (#876), so the add always sailed past the terminal row — and the collision with the running `cw dev-queue serve` lock left a duplicate `BLOCKED_ON_USER` row (`disposition: terminal_sibling`, `attempts: 0`, `session_id: null`) occupying a lane slot forever: `cw dev-queue remove` refused with two rows matching, `--all` would have deleted the legitimate row too, and `cw doctor --reap`'s existing dead-session collapse just reverted it to PENDING, which `park_terminal_sibling_tasks` immediately re-parked `terminal_sibling` again on the next reconcile pass. `_dispatch_auto_fix_ci` now resolves the ticket's own row and mutates it in place instead: `requeue_ticket(..., from_completed=...)` when it's terminal (same stage, no sibling minted), nothing beyond the follow-up dispatch tick when it's already active or parked — a `DispatchLoopLockedError` from that tick now says explicitly that the row is already requeued and the running loop will pick it up. A `terminal_sibling` `BLOCKED_ON_USER` row no longer counts toward its lane's occupancy cap (`occupies_lane_slot`, applied at every dispatch/board consumer), `cw dev-queue remove` gained `--status`/`--disposition` selectors so a stuck duplicate can be removed without `--all` catching the real row, and `cw doctor --reap` gained a dedicated wedge class that CANCELs a never-claimed `terminal_sibling` park (never reverts it to PENDING, which would just re-park it) while the existing dead-session collapse now leaves every `terminal_sibling` row alone rather than ping-ponging it.
- **Tracker comments this pipeline writes now carry a machine-readable `<!-- cw-agent-authored -->` marker, and a directive sourced from any comment that would destroy work is never actioned headlessly (#2097):** an automated session posts under the operator's own account, so an agent-written comment and one the operator typed were byte-indistinguishable — a pipeline-authored comment directing deletion of a remote branch holding ~48 files of work was read by a later Stage-3 session as binding operator instruction, and that session exited `blocked` on an *invented* `blocker.reason` (`stale_branch_restart_directed`) that exists nowhere in cw but read exactly like a documented routing code. `cw.gh.post_issue_comment` — the single choke point every Python-side comment goes through — now appends `AGENT_COMMENT_MARKER` unless the caller passes `operator_authored=True`, which only `cw dev-queue approve --post-marker` does (that comment records the operator's own invocation); `is_agent_authored` is the read side. A new **Comment provenance rule** section in `.claude/commands/auto-dev.md` states the trust rule once — a comment carrying the marker, a pipeline fixed header, or the plan-of-record post is agent analysis and can never be plan-approval evidence, a Step 1c.0 settlement answer, or a 4c send-back adjudication input; only an unmarked human comment or a `<!-- auto-dev-preflight-resolutions -->` comment carries operator authority — and the four reader sites now cross-reference it instead of each restating a hand-maintained header list (the #1650 list at Step 1a and its narrower duplicate in the Decision branch below it could, and did, drift apart). Every prompt-driven producer — the plan-of-record post, both blocking-findings rules, the consolidated park, the operator-actionable checklist, and the previously unmarked, header-less PR-link comment — is instructed to append the same marker line, GitHub and Linear alike. The same section adds the destructive-directive gate: a directive from ANY comment, marked or not, that would delete a remote branch, force-push or rewrite shared history, discard work, or close/reopen a ticket exits `blocked` with the newly registered `destructive_directive_requires_operator` and `retry_eligible: false` rather than acting — the same fail-closed reasoning as finalize's semantic auto-resolve, which now cross-references it. Separately, `blocker.reason` gains a warn-only `KNOWN_BLOCKER_REASONS` registry: the enum stays open (§4.2) and an unrecognised reason still parses and is surfaced verbatim, but it logs `blocker_reason_unknown`, reads ` (unrecognized)` in the `session.needs_attention` breadcrumb and `?reason` in `cw dev-queue tasks`' REASON column (a prefix, so the flag survives the 20-char truncation), with `x_` reserved as the explicit freeform namespace that opts out. A doc-conformance test parses `auto-dev.md`'s `blocker.reason` table and asserts every row is registered, so the prose and the registry cannot drift.
- **Reviewers now see the approved plan's declared file scope, and `cw review consolidate` cross-checks each finding's file against it before it can reach FIX NOW (#2101):** a plan's `## Decisions` explicitly excluding a file ("Drop the X client work, tracked as #NNNN") was prose the reviewer subagents never received and consolidation never checked a finding's file against — so a Stage-3 MUST_FIX targeting the excluded file reached the fix loop unchallenged, and a later round then blocked `plan_deviation` citing the very exclusion the reviewer was never told about, an oscillation observed on two more tickets on a typing-only ticket's fix loop. Every reviewer prompt now carries a `## Planned File Set` block inlining the plan's `## Files Modified` manifest and any excluding/deferring `## Decisions`/`## Adopted Assumptions` lines, with the instruction to cap an out-of-scope finding's severity at SHOULD_FIX rather than silently drop it. `cw review consolidate` gains a `--plan <path>` option (parsed with `cw.plan_files.parse_plan_files_modified`, the same mirror `.claude/scripts/check_plan_scope_conformance.py` already uses) that stamps a new `AcceptedFinding.in_plan_scope: bool | None` on every accepted finding — `None` when no plan was supplied or the finding has no diff anchor, `True` when the file is in the plan's manifest or the diff's own changed-file set (so an incomplete manifest can never manufacture a false exclusion), `False` otherwise. This is adjudication input only, never a rejection — the #1632 silent-drop regression this deliberately avoids repeating. `/auto-dev-review`'s Checkpoint 3a gains rule (4d), between the existing (4b) spec-citation and (4c) operator-send-back cross-checks: an out-of-scope MUST_FIX/SHOULD_FIX routes to DEFER (not FIX NOW) with a rationale naming the excluding plan clause, unless the plan's own `## Decisions` names the file back in scope, and a finding that is both NON_DEFERRABLE and out of scope is a self-contradictory plan resolved via the existing 4a `plan_deviation` exit. The rendered verdict comment tags an out-of-scope finding inline with `(outside planned file set)`.
- **`review.rejected_count`/`review.rejected_count_by_severity` now default to `null` ("not reported") instead of `0`, and `auto-dev-review.md` actually populates them, so a review with real mechanically-rejected findings can no longer read as clean (#2098):** the #2000 fields existed on the `Review` schema model but were never added to the Freeze rule or the Stage 3 Completion sentinel template, so every producer omitted them and the Pydantic default of `0`/`{}` silently stood in for "nothing rejected" — observed live on a round reporting `rejected_count: 0` in the terminal sentinel while the underlying review-verdict artifact recorded `rejected_count: 2` (two rejected MUST_FIX findings). The Freeze rule now names both fields, copied verbatim from the first `cw review consolidate` call, "never hand-computed and never omitted"; the sentinel template carries them as `null` placeholders. Separately, `auto-dev-plan.md`'s `resolution_consumed`/`resolution_evidence` (#1896) emission rule gains a clarifying clause: it is correctly scoped to Step 1c.0 settlement only, and a Step 1b `## Binding Pre-flight Resolutions` merge is not a settlement and must never emit these keys — widening it would defeat `cw.dispatch.productivity`'s anti-gaming crashloop ceiling.
- **`cw dev-queue approve` on a `plan_pending_approval` row now works on Linear-tracked tickets — the approval is recorded on the dev-queue row instead of only as a GitHub comment (#968/#1906 follow-up):** the approve command had two GitHub-only legs that together left every Linear ticket looping at the plan-approval gate. The only approval evidence `auto-dev-plan.md`'s Checkpoint 1 accepted for a resumed Large-scope draft was a tracker comment, and the only cw-side producer of one was `--post-marker`, which posts through `gh` and can only fail against a Linear id — so the re-dispatched plan stage never saw the approval and parked `plan_pending_approval` again, every round. Separately, `_plan_is_reviewed` (and the auto-adopt gate recipe's `_plan_of_record_body`) called the GitHub-only `fetch_approved_plan_comment` unconditionally, then fell back to `task.worktree_path / .cw/plan.md` — a field dispatch never stamps on the `TicketTask` — for signoff markers that Step 1f only writes after the gate; the fallback could never fire for a dispatch-driven row. A new `TicketTask.plan_approved_at` (dev-queue schema v35) is stamped whenever a PLAN-stage gate is released, on both the #968 same-stage re-park and the direct advance, threaded into the worker's `cw-context.json` `queue_metadata` (schema v7), and accepted by Checkpoint 1 alongside an approving tracker reply. The GitHub fetch is now gated on the resolved tracker (skipped when it is positively non-GitHub), the `.cw/plan.md` fallback resolves the real branch-derived worktree and trusts it only when the checked-out branch matches, and `--post-marker` says honestly on a non-GitHub tracker that no comment was posted and where the approval lives. A `cw dev-queue requeue --regress` into the plan stage clears the approval (a re-plan revokes it); #2102 tracks binding approval evidence to the specific draft that was read.

- **`scripts/install-skills.sh` now installs `.claude/scripts/` alongside the commands that invoke them, so `/prep-pr`'s backing script can no longer go stale under `~/.claude/scripts/` (follow-up to #2090):** cw owned `commands/prep-pr.md` but nothing installed `prep_pr_state.py` with it — the `~/.claude/scripts/` copy came from a separate `global-claude` checkout, sat three versions behind, and silently stripped Step 7's `gate-timeout` ladder. Every file this repo tracks under `.claude/scripts/` (including the `utils/` package the top-level scripts import via `Path(__file__).parent`) is now symlinked into `~/.claude/scripts/` **per file** — never per directory — so scripts that exist only in `global-claude` keep working, and the manifest-scoped prune never touches them. A regular file already at a destination is replaced with the symlink and named under `scripts replaced` in the summary, with the `git rm --cached` hand-over that finishes the move in `global-claude`; when its bytes differ from cw's source (hand-edits, a newer copy) they are kept beside the link as `<name>.pre-symlink.bak` first, so the replacement is reversible from a file rather than from git history. `check_imports.py`, this repo's CI smoke-import gate, is skipped via a new `scripts/excluded-scripts.txt`, the same single-source-of-truth mechanism as `excluded-commands.txt`; `cw doctor`'s `skills-commands-drift` check reads it too and now tracks `.claude/scripts/` as a third root, so the exact drift that caused #2090 is reported as `differ` instead of going unnoticed. `/prep-pr` Step 2's prose no longer claims nothing syncs the installed path.

## [1.45.5] - 2026-09-03

### Fixed

- **The SSH-key preflight gate now keys on the transport the client's push actually uses, so an HTTP(S) or local-path remote is never held PENDING on the state of an ssh-agent it will never touch (#1495):** `check_ssh_key_available` probes `ssh-add -l` and the gate fails closed on any probe error, so in an environment with no ssh-agent at all — a CCR container whose `origin` is an HTTP remote through a git proxy, where pushes work with zero SSH involvement — dispatch held the entire fleet PENDING with `skip_reason: ssh_key_gate` on a premise (pushes need an SSH key) that was simply false. A new `cw.ssh.push_remote_scheme` resolves the client repo's effective push URL via `git remote get-url --push origin` (so `insteadOf`/`pushInsteadOf` rewrites are honoured — the answer is the transport a push really uses) and classifies it `http` / `local` / `ssh` / `unknown`; the gate, now extracted into `_apply_ssh_key_gate` beside `_apply_disk_pressure_gate`, skips the probe entirely for `http` and `local` remotes and engages it unchanged for `ssh`. `unknown` (not a git dir, no `origin`, git missing, timeout, an unrecognised URL shape) deliberately engages the probe too, so a scheme-resolution failure keeps the gate fail-closed rather than silently disabling it — the helper can only ever narrow the set of clients the probe applies to, never widen a bypass. Both the `dispatch.tick` `ssh_key_gate` skip payload and `gate.ssh_key_bypassed` (#1437) now carry `remote_scheme` naming which transport engaged the probe, so a false gate is diagnosable from events alone. Composes with #1436 (IdentityAgent resolution when the remote *is* ssh) and #1437 (the operator escape hatch stays the last-resort override).
- **`/prep-pr` no longer hard-codes `~/.claude/scripts/prep_pr_state.py`, so a stale installed copy can no longer silently strip Step 7's gate-timeout ladder (#2090):** that path resolves to a separate `global-claude` checkout's `scripts/` directory that nothing syncs with this repo, and its copy predated #1432 — so every `gate-timeout` / `gate-elapsed` call failed with `invalid choice`, looked like a bad invocation rather than a stale install, and the agent fell back to picking its own timeouts (the exact judgment #1432 removed). Observed live on #2089's `/prep-pr` run, where the full-suite pytest gate ran on an ad-hoc timeout. Step 2 now resolves the script once — `.claude/scripts/prep_pr_state.py`, then `scripts/prep_pr_state.py`, then the installed `~/.claude/scripts/` copy as the fallback rather than the default — and refuses to proceed when the resolved copy cannot answer `gate-timeout`, printing a `STALE:` line instead of letting timeouts be improvised (headless: a `Step 2 script resolution` BLOCK). Every later call site in the file (`snapshot`, `check-scope`, `gate-timeout`, `gate-elapsed`, `clean`) goes through the resolved `"$PREP_PR_STATE"`, the prose says shell state does not persist between `Bash` calls so the path is substituted literally, and `/auto-dev-finalize`'s semantic-resolve gate run carries the identical resolver fence. Step 9's "prefer the checked-out repo script" fallback sentence, which pointed at a `scripts/` relative path that does not exist here, now names the real `.claude/scripts/` layout. Guard tests pin both fence copies identical (#1634's all-copies rule), assert no bare installed-path invocation remains, and execute the resolver against real command trees — repo copy wins over a stale install, stale-only stops loudly, none-anywhere stops loudly, and this repo's own tracked copy passes the check it ships.
- **`tests/test_disk.py` no longer compares two live free-space readings for exact equality (#2091):** `test_walks_up_to_nearest_existing_ancestor_for_missing_path` asserted `check_disk_usage(missing) == check_disk_usage(tmp_path)`, so any write between the two `shutil.disk_usage` calls — the suite's own tmpdirs and caches during a full run — shifted `free_gb` in the ninth decimal place and failed the `NamedTuple` equality, most likely under exactly the parallel dispatch load this project exists to run. The test now spies on `shutil.disk_usage` and asserts the claim it was actually making — the missing path resolves to its nearest existing ancestor — plus the tolerance-shaped sanity checks its siblings already use.

- **`/prep-pr` Step 8 now finds a project ship-it that ships as a skill, not only one that ships as a command:** the step probed a single path (`test -f .claude/commands/ship-it.md`), so a repo whose ship-it lives at `.claude/skills/ship-it/SKILL.md` — commonly a symlink into `.agents/skills/ship-it/` — read as having no ship-it at all. Interactively that meant a STOP telling the user to create the ship-it they already had; headless it meant a `no project /ship-it` BLOCK, which `/auto-dev` finalize routes to a human, for a branch that could have shipped unattended. Step 8 now probes all three supported layouts, prints each hit's resolved path so a `.claude/skills` → `.agents/skills` symlink reads as one ship-it rather than two, invokes a skill-layout ship-it through the `Skill` tool (falling back to reading its `SKILL.md` where no `Skill` tool exists), prefers the command form if a repo genuinely has both, and names every probed path in the STOP/BLOCK message. `/auto-dev-finalize-appendix`'s operator prompt for that BLOCK says the same. Step 8 also gains a tie-break for the case where both skill paths exist as *different* files (prefer `.claude/skills/`, name the shadowed `.agents/` copy) — the symlink dedup does not cover it. `/setup` Step 6 carried the identical single-path probe and would have bootstrapped a command stub beside a working skill, which Step 8's command-wins precedence then prefers over the real ship-it: it now probes the same three layouts and skips the bootstrap when any of them matches. `/setup --reset` no longer routes a skill-layout repo into the command-template copy (that path writes `.claude/commands/ship-it.md`, which would shadow the skill it was asked to reset): an existing command is overwritten in place as before, an existing skill is left alone or hand-edited — there is no skill-flavored template, and the command one would produce a `SKILL.md` with the wrong frontmatter — and a skill→command migration is an explicit request with a resolved, symlink-aware removal step rather than a `--reset` side effect. Guard tests pin every prose copy of the layout list — both probe fences, the STOP message, the Notes bullet, the appendix prompt, and `/setup`'s Step 6 intro and bootstrap question — following #1634's all-copies rule, and execute both extracted fences against real command-, skill-, symlinked-skill-, and both-present trees, so a narrowing regression fails loudly instead of resurfacing as a spurious BLOCK.

## [1.45.4] - 2026-09-01

### Fixed

- **Reviewers are told the session worktree is shared and read-only, and a MUST_FIX about session-transient tree state no longer hard-blocks a round the session has already proven clean (#2087):** in a live large-scope round, the Test Reviewer ran a revert-and-rerun verification directly against the orchestrating session's shared worktree; two sibling reviewers observed the transient uncommitted mutation and each filed a MUST_FIX about working-tree divergence, `cw review consolidate` rejected both (they set `no_diff_anchor: true` against a real file/line), and #1714 then exited the round `review_blocked` — even though the session had verified the tree clean before dispatch and after consolidation and the reviewed diff was never affected. Net cost: a wasted review round, a real MUST_FIX and two SHOULD_FIX left un-bucketed, and an operator round-trip that could only end in "dismiss". Every reviewer prompt now carries a verbatim shared-worktree rule (read-only; request a kill-check in `suggested_fix` instead of running it; never file transient tree state as a finding or smuggle it through `no_diff_anchor`), the Test Reviewer spec says the same, and Step 3a captures `git status --porcelain` / `git diff HEAD --stat` before dispatch and again after consolidation. Checkpoint 3a gains a single, narrow carve-out on the #1714 exit: a rejected MUST_FIX whose subject is transient tree state — not diff content — is dismissed with both clean-tree captures quoted in the tracker comment and a `transient_state_finding_dismissed` friction highlight, if and only if both captures exist and were empty. Anything else stays on the exit.

## [1.45.3] - 2026-09-01

### Fixed

- **A review finding whose cited line resolves against nothing in the diff but exists in the file on disk is now degraded to file-level and adjudicated on its text, instead of being dropped as `invalid_line_reference` (#2081):** a MUST_FIX about a branch ~1000 commits behind its base ("required base update was skipped before editing shared configuration") was correct and load-bearing, but its line citation had drifted, the content-based rescue (#2007) found nothing in the diff to re-anchor it to, and the finding was mechanically rejected before adjudication — parked for the operator as a one-line summary plus a rejection code, and caught only by an out-of-band manual check. Line numbers are the least stable part of a finding and drift in exactly the stale-base situation where such a finding matters most, so `invalid_line_reference` was filtering hardest precisely when the finding was most likely to be real. Under the worktree opt-in, `_classify_drifted_finding` now returns a new `line_anchor_degraded` verdict when every cited line is within the on-disk file (an out-of-range citation stays `line_reference_out_of_range`; an unreadable file stays `invalid_line_reference`), and `validate_reviewer_document` routes it to `accepted` as a file-level finding with a new validation-stamped `Finding.anchor_degraded` flag — the #1632 `unanchored` precedent, which already adjudicates a finding on nothing more than its path existing on disk. The flag is hidden from the reviewer-facing schema (a reviewer-sent value is reset), so it can only ever mean validation dropped the anchor. The verdict comment annotates such findings inline so the adjudicator weighs the text rather than mistaking them for reviewer-filed file-level findings, and `/auto-dev-review`'s bucket rules say the same. Separately, the operator-facing park for a MUST_FIX that *is* still mechanically rejected now renders the finding's full original text — consequence, suggested fix, and verbatim evidence — under the rejection line, so it reads as "a MUST_FIX went unevaluated" rather than "the reviewer made a citation error".

## [1.45.2] - 2026-09-01

### Fixed

- **`build_aiderignore` now escapes gitwildmatch metacharacters when writing literal tracked paths into the generated `--aiderignore` file (#2072):** the file is parsed as glob patterns, not literal paths, so any tracked path with a bracketed segment either crashed aider deterministically — a reversed character range like `[sort-panel]` (a natural Next.js route-dir convention) made `pathspec` raise `re.error` inside `sanity_check_repo`, before the model was ever contacted, killing every aider-backed impl run in the repo as `aider_no_output` — or, when the pattern happened to compile, silently fenced the wrong file: `a/[b]/c.py` matched `a/b/c.py` instead of itself, so the plan scope fence quietly stopped blocking the file it named and blocked an unrelated one, with no error at all. `\` `[` `]` `*` `?` are now escaped (backslash first) in cw's own block and negation lines; a pre-existing repo `.aiderignore` is still merged in verbatim, since its lines genuinely are glob patterns. Regression tests assert the generated file against `pathspec` itself — the matcher aider feeds it to — covering the crash mode, the wrong-file fencing mode, and the bracketed-manifest-path negation.
- **The review fix loop's `pending_fix_dispatch` handoff now either spawns its fix session or pages, and its unparks no longer charge the attempt ceiling (#2075):** three occurrences in one operating day showed handoff records going unconsumed. The silent variant's mechanism: the handoff row is meant to stay RUNNING, but any non-sentinel RUNNING→PENDING revert (crash/phantom/stall sweeps) could re-park it with the record untouched, and `_claim_next_pending` — which never looked at the field — then dispatched a fresh REVIEW session whose live worktree made every subsequent `dispatch_fix_agent` attempt raise `HookContextConflictError`, retried silently forever with no `fix_dispatch_failed` and no `session.needs_attention`. Claim now holds any row carrying `pending_fix_dispatch` or `fix_dispatch_session_id` (the fix-dispatch pass owns it and dispatches regardless of row status), and a conflict on a handoff older than 15 minutes escalates through the loud failure path instead of retrying — the writing REVIEW session went terminal long ago, so a persisting conflict means the spawn will never succeed. Separately, both fix-dispatch unparks now pass `unproductive=False`: the routine completion unpark is progress (a full review round ran AND its fix session went terminal), and the failure unpark follows a round that produced a real action list — charging both made every healthy fix cycle count double against the attempt ceiling, blocking fully-approved finalizes behind `attempt_cap_blocked` and reading as instability that never happened.
- **The `dispatch_loop_stale` watchdog no longer false-pages ~90s after a healthy loop's queue-draining claim tick (#2076):** two compounding defects. A `dispatch.tick`'s `pending` payload is the tick-*start* snapshot, so the tick that claims the queue's last row records `claimed=1 pending=1`; the shared `_stale_pending_clients` predicate read raw `pending`, so once that final claim tick aged past `TICK_STALE_SECONDS` it looked like abandoned work (observed twice in one day: `pending=1 age_s=91` right after a successful claim, with no row actually pending). The predicate now reads `pending - claimed`, which also applies to `cw doctor`'s loop-liveness check by shared construction. And the watchdog scanned *before* the iteration's `dispatch_tick`, so the newest recorded tick at scan time was always a full iteration old — sleep plus the guarded pre-tick passes (PR hydration's `gh` calls included) plus the tick's own spawn work routinely exceeds the 90s threshold; the scan now runs after `dispatch_tick`, so a healthy loop's newest tick is seconds old when scanned (`--once` still scans exactly once, after its single tick).

## [1.45.1] - 2026-08-31

### Fixed

- **A codex review finding carrying `null` in the two #1837 admission-rationale fields is no longer mechanically rejected as `schema_invalid` (#2070):** the OpenAI strict-mode schema transform (#1364) wraps every defaulted field nullable rather than omittable, so codex faithfully emits `transitive_impact_evidence: null` / `release_critical_exception: null` on every finding that doesn't invoke the out-of-delta exceptions — and `Finding` typed both as plain `str`, so every such finding failed `model_validate` and was rejected before adjudication. In the observed incident a genuine MUST_FIX and a SHOULD_FIX were both discarded (`must_fix_initial=0`), the session parked as `codex_must_fix_mechanically_rejected`, and the ticket burned dispatch attempts to the cap on a pipeline defect rather than anything wrong with the change under review. A `mode="before"` normalizer now maps `null` to `""` — blank and null both mean "the exception was not invoked" — mirroring `_null_no_diff_anchor_to_default`, the fix for the identical gap #1817 opened (and #1837 reopened) in this same producer/consumer drift family as #190/#191. A new contract test walks every nullable-wrapped `Finding` field in the strict output schema and asserts the consumer model tolerates `null` for each, so the next defaulted field added without a matching normalizer fails in CI instead of silently discarding real findings at review time.
- **The review fix loop's async dispatch now actually runs instead of dying on every attempt (#2064):** `dispatch_fix_agent`'s spawn reaches `spawn_create_impl`'s own `sessions_lock()` acquisition, so it could never run from inside `_run_terminal_backstops_and_sweeps` while `reconcile()` still held `sessions_lock` — every attempt died with `SessionsLockReentryError`, silently swallowed by a broad `except CwError`, and no fix session was ever spawned. `run_fix_dispatch` is hoisted to `core.reconcile()`'s own post-lock pass (unconditional, ahead of the `completed_ticket_ids` early return so it still runs every tick). Since this makes the previously-dead `_act_on_pending_fix_dispatches` loop execute for the first time, a per-tick spawn cap (`_MAX_FIX_DISPATCHES_PER_TICK = 3`, mirroring `dispatch/pr_gate.py`'s `_MAX_PROBES_PER_TICK`) now bounds its fan-out, since this loop bypasses host_capacity/lane admission by design.
- **`cw review consolidate` now rescues a review finding whose evidence text is genuinely present elsewhere in the file, instead of mechanically rejecting it on line-number mechanics alone (#2019):** `_evidence_in_claimed_lines` missing (the `evidence_not_in_diff` path) used to reject outright, even when the finding's declared line was a valid anchor and its evidence quote was verbatim, real diff content just outside the (already #1792-widened) claimed window — three real-world occurrences shipped or nearly shipped defects because of it. A new `_classify_mislocated_finding` gives the evidence-gate the same unbounded, whole-file content rescue the anchor-gate already had via `_content_rescue_anchor` (#2007): a hit accepts the finding, and `_resolved_finding` gains a matching persist-time rescue so the finding's *persisted* anchor is corrected too, when that correction is possible without ever pointing at a context line. `_evidence_window_discrepancy_detail`'s message now notes when the unbounded rescue also ran and found nothing, so a genuine `evidence_not_in_diff` rejection's `detail` tells an operator both tiers were tried.
- **`worktree_gc._has_unpushed_commits` now resolves the checked-out branch's real upstream via `@{u}` instead of assuming `origin/<branch>` (#2053):** it previously compared unpushed-commit counts against `origin/<branch>` by name, so a branch pushed under a different name or without that exact remote ref was misjudged. It now resolves the actual configured upstream and falls back only when none is set, matching the same fix already applied to `_has_unpushed_commits`'s sibling helper `worktree_has_unsaved_work` under #2050.

## [1.45.0] - 2026-08-27

### Added

- **`cw queue peek`'s idle detection now blends in a spawned subagent's own liveness (#2028):** `idle_m` previously resolved exactly one transcript per RUNNING task and never looked at a subagent's own transcript, so a session actively waiting on a working subagent could read as stuck (`idle_m > 15min`, no PR) and get a false STOP-OR-PEEK recommendation. A new `cw._transcript.subagent_transcript_paths(project_dir, csid)` locates a parent session's own `<csid>/subagents/*.jsonl` (scoped narrower than the existing project-dir-wide rglob so a sibling session's leftover subagents in a reused worktree are never picked up), and `queue_peek._newest_subagent_ts` finds the freshest child activity, inheriting `parse_transcript`'s `away_summary` immunity. `format_row` blends the child timestamp into `idle_min` — most-recent-activity-wins, so a working child rescues a parent that looks idle, and a dead/absent child never makes `idle_min` look worse than the parent-only value did — and appends a reason suffix naming the rescuing child. The `unproductive_attempts` STOP arm in `recommend()`/`_score_session()` is likewise suppressed when a child is demonstrably active, falling through to `_stall_check` so it consults the same blended `idle_min` instead of firing on attempt count alone.
- **`create_worktree` now reports a colliding foreign worktree by name instead of surfacing git's bare stderr (#2034):** a branch already checked out elsewhere — most often an orphaned harness `Agent(isolation="worktree")` workspace cw's own GC never scans, since it carries no `Session`/`TicketTask` row (#2017) — used to bubble git's raw "already used by worktree at '<path>'" fatal straight through. A new `BranchHeldByWorktreeError` names the holder path, reports whether it looks clean or dirty, and gives the exact `git worktree remove` command either way. The holder itself is never touched, since cw cannot verify it is finished with. Separately, `_record_lane_spawn_error` now collapses `last_error` to a single line before a `LANE_PAUSED` circuit-breaker event: some raise sites (e.g. a `WorktreeError` embedding git's multi-line stderr) legitimately contain newlines, which previously broke `cli.queues._format_event_line`'s one-event-per-line rendering contract.

- **`cw guide` documents the dropped-approval hazard and stage-keyed monitor emission (#2033):** three new Gotchas bullets close a gap where an orchestrator reading a burst of monitor events could narrate them instead of executing an operator's answer that arrived in the same turn. They cover: an operator answer and monitor events share one tool-result channel, so the answer must be executed as the next step, not summarized alongside the noise; `cw dev-queue approve` clears the queue-state gate but is not itself the Large-scope carve-out's required live ticket-comment evidence, and skipping the comment silently re-parks the ticket; and a watcher that emits on every status change (including the non-actionable `pending → running` half of all events) should key emission on stage transitions and `blocked_on_user` arrivals instead, using `cw queue peek` for periodic liveness and `cw event tail --type`/`--dedup-terminal` to narrow the stream.

- **`--base` verification is now mandatory (mutually exclusive with a new `--no-base-check` escape hatch) on `cw review consolidate`, and `cw review verify-fixes` gains the same pair plus `--worktree` and a required `reviewed_sha` field (#1988):** `--base` on `consolidate` was previously optional with a silent skip when omitted — a payload could reach adjudication with a diff nobody verified against real git history, and nothing said so. `--base` and `--no-base-check` are now mutually required: a `click.UsageError` (exit code 2) is raised unless exactly one is given, mirroring `dev_queue_prune`'s `--client`/`--all-clients` guard shape. `verify-fixes` gains the identical `--base`/`--no-base-check` pair, a new `--worktree` option (mirroring `consolidate`'s), and a required `reviewed_sha` field on its request envelope — wiring the existing `_check_diff_matches_base` (#1924) helper onto the fix-verification path for the first time, so a "fixed" disposition can no longer be adjudicated against a hand-typed or corrupted fix-cycle diff either. `.claude/commands/auto-dev-review.md` is updated to pass `--base` unconditionally at both call sites (Checkpoint 3a and Step 3c), never `--no-base-check` — which is reserved for tests and human post-hoc recovery debugging — threading a new `CHECKPOINT_3A_SHA` variable between the two checkpoints so Step 3c has a concrete base ref instead of a prose placeholder.
- **The auto-dev review fix-loop wedge — a parent that ends its turn awaiting a subagent completion notification that silently never arrives — is now closed on both sides (#2012):** a fix-loop dispatched asynchronously by `auto-dev-review.md` Step 3b, if the spawn itself failed, left the parent waiting forever with no sentinel, no error, and a queue row stuck `running`. `cw agent-spawn-verify` is a new command the orchestrator runs in the same turn as the spawn — a bounded, single-call check (not a poll loop) confirming a real subagent transcript appeared before the parent ends its turn to await one. On the watchdog side, the liveness sweep's subagent-await suppression (which previously silenced the `SESSION_NEEDS_ATTENTION` distress signal for the life of any outstanding spawn) is now bounded by a new `fix_loop_await_deadline_minutes` config field: past the deadline, suppression lifts and the signal fires under a discriminating `fix_loop_await_deadline_exceeded` reason. Still signal-only — the deadline stops suppressing a signal, it never dispositions or kills anything (ADR-0014).

- **`cw dev-queue clear` now previews by default and requires `--confirm` to delete (#2003):** `clear` was the only bulk-delete command with no gate -- `-c <client> [-s <status>]` deleted every matching row immediately, including RUNNING (live sessions) and BLOCKED_ON_USER (parked work) rows, and its `--help` text called this "queue hygiene." It now takes the same `--dry-run`/`--confirm` pair `prune` (#382) does: without `--confirm` (or with `--dry-run`) it only reports what would be deleted, and a confirmed run derives its candidate set exactly once under the dev-queue lock so it cannot delete more than it reports. With no `--status`, RUNNING, BLOCKED_ON_USER, and AWAITING_OPERATOR_SIGNOFF (the existing `OCCUPIED_LANE_STATUSES` set) are now excluded from the sweep; naming one of them via `--status` still deletes it, since `clear` (unlike `prune`) must remain able to force-clear a stuck or parked row when an operator asks for it by name.

  - **BREAKING -- `clear` no longer deletes anything without `--confirm`.** Any non-interactive caller of `cw dev-queue clear` that relied on the old immediate-delete behavior now gets a preview and a "nothing was deleted" message instead of a mutation; add `--confirm` to restore the previous effect. No in-repo caller under `docs/` or `scripts/` was found to invoke `clear`.
- **Every mechanically-rejected review finding below MUST_FIX now leaves a trace instead of vanishing silently (#2000):** #1714 gave a mechanically-rejected MUST_FIX finding a signal and a force-block, but a SHOULD_FIX/DEBT/NIT/PRINCIPLE rejection was deleted with no counter anywhere — a review that had thrown findings away rendered and reported byte-identically to one that genuinely found nothing. `ReviewVerdict` gains `rejected_count`/`rejected_count_by_severity` (a superset tally of `rejected_must_fix`, stamped in `consolidate_verdict` from the same `all_rejected` list) plus `downgraded_disposition_count`, the sibling counter for the other silent-deletion path — `fixed` dispositions `verify_fixed_dispositions` downgrades to `dropped` because the fix-cycle diff never touched the cited location. Both counters are additive/default-zero, threaded through to the `AUTO_DEV_RESULT` sentinel's `Review` model so an orchestrator reading only the terminal sentinel sees them without opening `.claude/review-verdict.json`, and logged and rendered in the CLI review comment. They deliberately do not feed `Health.recommendation` — counting and rendering satisfy "impossible to ship silently" without folding a matcher miss into a gate that today means "coverage degraded". No `schema_version` bump (docs/headless-contract.md §8, Note A13). Follow-ups tracked separately: #2008 (a stale discard instruction in `auto-dev-review.md`), #2009 (verify-fixes audit trail + `downgraded_disposition_count` sentinel/render parity), #2011 (`review_adjudication.py` module-size split).

### Fixed

- **Worktree dirty-detection now resolves the real upstream of the checked-out branch instead of assuming `origin/<branch>` (#2050):** `_has_unpushed_commits` previously verified `origin/<branch>` by name and, if absent, fell straight to comparing against `origin/<default_branch>` — so a worktree whose branch was pushed under a different name, or whose upstream pointed elsewhere, was misjudged as having no canonical remote. It now resolves the worktree's actual upstream via `@{u}` on the checked-out branch and only falls back to `origin/<default_branch>` when no upstream is configured at all. `reconcile._shared._worktree_dirty_by_path` — used for DAEMON sessions, which always have `session.branch == None` in production — now forwards its own `worktree_path` through to `worktree_has_unsaved_work` (previously it silently re-derived the branch but dropped the path), so dirty detection actually inspects the worktree it was given rather than the canonical `worktree_path_for(client, branch)` location.

- **`cw queue peek` no longer STOPs a demonstrably live session (#2044):** `_score_session`'s age arm (`age_min > 55`) read no idle signal at all, and its `unproductive_attempts` arm only checked `child_active` (a subagent-only liveness signal added by #2028/#2038) — neither consulted the main session's own `idle_min`, so a session actively writing to its own transcript could still get told to STOP. A new `IDLE_LIVE_MAX_MIN` constant and `_gate_stop_on_liveness` helper are applied once, in `recommend()`, after every `_score_session` arm has returned: any STOP-flavored verdict is downgraded to PEEK (with a caveat appended) when `idle_min ≤ 2.0`. `idle_min is None` (no signal) does not suppress STOP, mirroring `_reached_deep_stage`'s existing "unknown = no signal" convention. One verdict-level gate covers every arm, present and future, instead of each arm re-deriving its own liveness check the way #2038's per-arm `child_active` fix did.

- **One schema-invalid finding no longer deletes every sibling finding in the same reviewer's document (#2029):** `ReviewerFindingsDocument.findings` is a `list[Finding]`, and Pydantic's list validation is all-or-nothing — so a single item failing a field or model validator (a missing `evidence`, a severity outside the Literal) made the *entire* `model_validate` call raise, discarding every well-formed sibling before `validate_reviewer_document`, which owns per-finding mechanical rejection, could run at all. The Claude-native path surfaced this as a `DocumentsFromReadError` the pipeline treats as a hard error; the codex path converted it to `CODEX_REVIEW_UNPARSEABLE`. Either way a reviewer's whole pass was lost over one malformed finding. A new `parse_reviewer_document` replaces the strict `model_validate` at both call sites (`cli/review.py::_load_reviewer_document` and `codex_review/_context.py::_parse_reviewer_document`), validating each `findings[]` item independently first: the survivors build the document and each casualty becomes an ordinary `RejectedFinding` under a new eighth `RejectedFindingReason`, `"schema_invalid"` — the only one produced before `_classify_finding` ever runs.

  - **The casualties reuse the existing machinery wholesale.** `_select_rejected_must_fix` (#1714) and `_count_rejected_by_severity` (#2000) are already generic `.get()`-based readers of `RejectedFinding.raw`, so a schema-invalid MUST_FIX force-blocks for operator review, and every severity is counted and rendered, with no new gating code. `consolidate_verdict` gains one additive `pre_validation_rejected` kwarg that seeds `all_rejected` before the per-document loop; every existing call site is unaffected.
  - **The rescue is per-item only.** A `findings` key that is not a list, a payload that is not a dict, or a document whose surviving findings still cannot satisfy its own invariants remains a structural failure and raises exactly as before. `.claude/commands/auto-dev-review.md`'s Checkpoint 3a non-zero-exit contract is narrowed accordingly — "a schema violation" now reads as a *structural* one, since a per-finding violation is a normal adjudication path.
  - **The residual case is counted rather than silently lost.** When a document genuinely cannot be built, no per-finding record exists — so `ReviewerRunFailure` gains a best-effort `discarded_finding_count`/`discarded_finding_severities` tally read off the raw payload, and `ReviewVerdict` gains `run_failures_with_should_fix_discards` selecting the failures that were claiming a MUST_FIX **or SHOULD_FIX**. That threshold is one step stricter than the per-finding MUST_FIX-only gate on purpose: there the finding's own text survives in `.rejected` for an operator to read, here only a count remains. Those failures park the run under a new `codex_reviewer_failure_discarded_findings` blocker reason, ordered ahead of `codex_review_partial` ("findings we threw away unread" is more specific than "the roster was incomplete") and behind both MUST_FIX branches, and render their own section on the posted comment. Deliberately not retry-eligible — an identical pass reproduces the identical schema mismatch. The inline `_ConsolidateInput.documents` array path has the same all-or-nothing limitation and is tracked separately as #2042; `_verdict.py`'s module-size split is #2043.

- **`create_worktree` no longer discards a branch's pushed history when only its local ref is gone (#2032):** it previously checked `refs/heads/<branch>` alone before falling back to creating a brand-new branch from the client's default branch, so a branch whose local ref was deleted (e.g. `auto-dev-review.md`'s fix-loop `git branch -D` reset) but that still existed on `origin` was silently recreated from `origin/main`, discarding its real pushed history. Resolution is now three-way: local ref present uses it as before; local ref absent fetches and checks `origin/<branch>`, resuming the worktree from there if present; only when neither exists does it fall through to `_resolve_branch_start_point`'s `origin/<default-branch>` ladder to create a genuinely new branch.
- **A review finding whose cited line drifted beyond the ±3 tolerance is now re-anchored by its own evidence text instead of being thrown away (#2007):** #1715's `_LINE_ANCHOR_TOLERANCE` repairs a citation that missed its true line by one to three; past that the finding was rejected as `invalid_line_reference` — or, on the fix-verification path, had its `"fixed"` disposition walked back to `"dropped"` — even when the evidence it quoted was genuinely present in the diff, just further down because an earlier hunk grew. A scan of 3,318 transcripts found 52 such downgrades across ~31 already-shipped tickets, plus live review-time false-rejects. A new content-based rescue searches for the evidence text with no line bound at all, delegating the actual match to the existing `_reconcile_evidence_window` so #1714's no-gap-synthesis floor and #1976's normalization carry over unchanged rather than being reimplemented. Strictly additive at all three call sites: a rescue that finds nothing leaves the existing rejection or downgrade exactly as it was.

  - **Each of the three call sites keeps its own substrate on purpose.** Classification searches `file_window_text` (context and added lines), the same substrate the evidence-quote check already matches against. Anchor persistence searches the narrower `file_line_text` (added lines only), preserving #1738's invariant that a persisted anchor never points at a context line — a finding rescued on a context line at classification therefore keeps its declared anchor rather than being snapped onto that line. Fix substantiation searches `file_diffs` for a genuinely removed (`-`) line, which has no new-file line number and so exists in no other substrate; it matches removed lines exclusively rather than substring-matching the whole hunk, since a plain substring cannot tell deleted code from untouched context elsewhere in the same file, and reporting a fix as substantiated when the cited code was never removed is the exact false accept that bar exists to prevent.
  - **`line_reference_out_of_range` is a new `RejectedFindingReason`**, split off the generic `invalid_line_reference` for the citation naming a line the real file does not have at all — an invented position no re-anchoring could repair, versus one that merely drifted. Produced only when a caller opted into the `--worktree` fallback (there is otherwise nothing to measure the file's length against); without one, the pre-existing reason is byte-identical to before. Its `detail` names the file's actual length, so the distinction is diagnosable from the sentinel alone.
  - The pure text-matching primitives move to a new `cw.review_findings._text_match` leaf and the rescue itself to `_reanchor`, so the two consumers share one implementation without an import cycle; `_validation.py` drops from 910 to 853 lines as a result.

- **`cw review consolidate` no longer mechanically rejects a valid finding over formatting trivia (#1976):** three shapes were observed bouncing real MUST_FIX/SHOULD_FIX findings back to the operator as `evidence_not_in_diff`. Two were genuine matcher defects and are fixed here — a Unicode em dash (or en dash, curly quote, or non-breaking space) quoted where the diff carries the ASCII form, and a `-`/`+` diff-pair quote for a single rewritten line, whose removed half has no new-file line number and so exists only in `file_diffs`. The third (evidence missing its leading `+` marker) was already handled correctly by #1715's per-line marker strip and is now regression-locked. Both evidence-comparison paths — `_evidence_in_claimed_lines`'s primary finding-evidence path and `_substring_in_diff`'s escalation-`evidence_quote` path — now apply diff-marker stripping and Unicode-punctuation folding identically; the diff-pair rescue stays scoped to the primary path only, since an escalation quote carries no declared line range for it to resolve against. Strictly additive: evidence absent from the diff under every normalization and the rescue stays rejected (#1714's false-accept floor), and a rejection's `detail` now names which normalization and rescue stages ran, so the next false-reject is diagnosable from the sentinel alone.
- **The review fix loop's agent now launches as a `cw`-owned session instead of an invisible harness subagent (#2017):** `auto-dev-review.md` Step 3b spawned its fix agent with the harness `Agent` tool and `isolation: "worktree"` — a worker cw could not see, could not control the placement of (the harness picked the worktree, so a branch could end up checked out somewhere cw's GC never scans), and could not verify the launch of beyond #2012's transcript-appearance probe. The fix agent is now dispatched by a new `dispatch_fix_agent` recipe (`cw.reconcile.review_recipes.fix_agent`, modeled on `address_review`'s `_dispatch_address_review`) under a new `SessionPurpose.FIX`, excluded from `WORKER_PURPOSES` the same way `ORCHESTRATE` is. The recipe provisions the ticket's branch-keyed worktree via the same `create_worktree` every other pipeline stage reuses, verifies HEAD landed on the expected `origin/<branch>` commit (replacing an agent eyeballing `git log --oneline -1`), merges `origin/<default-branch>` so the fix lands on top of any sibling PR that merged mid-pipeline, and aborts the merge and raises naming the conflicting files rather than forcing or auto-resolving. The dispatch is **asynchronous, and issued by the orchestrator rather than by the review session**. It has to be: cw provisions one worktree per `(client, branch)` with no per-purpose dimension, so the fix session's worktree *is* the review session's, and `spawn_create_impl` refuses to overwrite a hook context naming a still-live session — with no exemption for "that session is my own parent". A review session dispatching its own fix agent is therefore refused on every cycle, structurally, forever. Instead the review session records the action list on its dev-queue row (`TicketTask.pending_fix_dispatch`, dev-queue schema v34, carrying the prompt text rather than a worktree path that would die with the worktree) and exits with `blocker.reason: "fix_loop_pending_dispatch"`; a new always-on reconcile module (`cw.reconcile.fix_dispatch`) picks it up on a later tick, from a process resident in no worktree, and spawns the fix agent then. It is sited alongside `gate_recipes`/`escalation` rather than inside `review_recipes` deliberately — that package's master switch defaults off, and inheriting it would silently disable the fix loop for every client that never opted in. `dispatch/routing` short-circuits the new blocker reason before the generic blocked handling, so the row stays RUNNING (invisible to `claim.py`'s PENDING-only reclaim, which is what prevents a second REVIEW session being dispatched mid-fix) and is unparked to PENDING automatically once the fix session goes terminal, resuming at `s3_fix_loop, cycle_{N+1}` off the existing `Auto-Dev-Fix-Cycle` trailers. Because no session is running when an asynchronous dispatch fails, failures surface as `stage.errored`/`session.needs_attention` events rather than a blocker reason — `fix_loop_dispatch_unverified` is retired, replaced by `fix_loop_pending_dispatch`. Two further fixes inside the recipe: a successful spawn now records `session.spawned`, mirroring `dispatch/claim.py`, so a fix session is as auditable as any other; and the live-session refusal moved ahead of the fetch/merge, so a dispatch that cannot succeed no longer mutates the worktree on its way to failing — with the `git merge --abort` exit status now checked, so a failed abort reports a possibly-mid-merge tree instead of claiming it was left clean. Step 3b no longer removes the worktree or deletes the local branch ref at all; `create_worktree` takes its idempotent-reuse path. `cw agent-spawn-verify` itself is unchanged and kept, redirected from a pipeline call site to a standalone operator diagnostic and the shared transcript-resolution leaf #2028's `cw queue peek` consumer builds on.

## [1.44.0] - 2026-08-25

### Added

- **`cw guide` now documents three contracts that previously failed silently (#2015):** the operator guide ships inside the package, so it is the one documentation surface present wherever the binary is — a worker dispatched against a client repo loads that repo's `.claude/`, never claude-workspace's. Three rules that lived only in source or pipeline prose are now in it. (1) Pre-flight resolutions are binding only when the comment or body carries the literal `<!-- auto-dev-preflight-resolutions -->` marker; `/harden-ticket` appends it, a hand-written comment does not, and omitting it fails silently — including making a reviewer's "missing `## Pre-flight Resolution Conformance` section" finding a false positive. (2) A session waiting on a subagent never raises `session_unresponsive` at any age, because that signal requires no pending subagent spawn — so `cw queue peek`'s `idle_m` vs `age_m` is the only positive liveness check. (3) `/ship-it` and `/prep-pr` push `git branch --show-current`, which is the session branch inside an orchestrator worktree; check out the feature branch before delegating. The guide's `cw dev-queue clear` entry, which described an unguarded bulk delete as "queue hygiene", now states that it removes RUNNING and BLOCKED_ON_USER rows with no dry-run and no confirmation, and points at the new `prune` as the safe alternative.

- **`cw session prune` archives old completed/failed sessions, and session lookup is now archive-aware (#1983):** a new `session_retention` module (`prune_sessions`, `find_session_by_id`) backs a new `cw session prune` command that moves terminal sessions older than a retention window out of the hot `sessions.json` into dated archive files, keeping the live state file small. `find_session_by_id` (replacing the old `_resolve_session`) now falls back to scanning those archives when a session isn't found in the live state, so `cw resume`/`cw status`/session-inspect lookups keep working for archived sessions, and warns when a truncated archive scan may have missed a match. The per-session migration walk in `migrate_cw_state` is now version-gated so it's skipped once state is already current.

- **`_poller_tick` skips its load/poll/save cycle when neither state file changed (#1981):** the queue-channel poll tick previously ran a full `load_state()` (up to 12 MB `sessions.json`) plus `load_dev_queue()` every 2s regardless of whether anything moved. A new `_stat_for_change_detection` probe ((`st_mtime_ns`, `st_size`), any `OSError` treated as "changed") backed by two module-level guard-state singletons now skips the load-compute-save cycle entirely when neither `sessions.json` nor the dev-queue store changed since the last tick that actually ran one. The operator-bridge call stays unconditional and outside the guard, preserving the #1002/RFC-0008-W3 ordering guarantee.

- **`cw dev-queue prune --older-than <days>` retires stale terminal queue rows in bulk (#382):** `cw dev-queue remove` deletes one ticket at a time, so a queue that has accumulated months of COMPLETED/FAILED/CANCELLED rows had no maintenance path short of `clear`, which is indiscriminate. `prune` deletes only rows strictly older than `--older-than` days (default 90), and **previews without deleting anything unless `--confirm` is passed** — `--dry-run` says the same thing explicitly and wins if both are given. Each removed row emits the existing `task.deleted` event with a new `reason=operator_prune`, so a bulk deletion is as auditable as a single `remove`. Unrelated to `cw event prune`, which trims the event log rather than the queue.

  - **A confirmed run cannot delete more than it reports.** `prune_tickets` derives its candidate set exactly once, inside a single dev-queue lock acquisition — the same lock the dispatch loop takes — and deletes precisely that set, then the CLI renders that call's return value. Previewing first and deleting second would re-derive the set under a later lock, leaving a window in which a concurrent dispatch tick could grow the deleted set past what the operator was shown; the `--confirm` path therefore makes exactly one library call and never consults the unlocked preview helper.
  - **Live and operator-parked work is never prunable at any age.** RUNNING, BLOCKED_ON_USER, and AWAITING_OPERATOR_SIGNOFF (the existing `OCCUPIED_LANE_STATUSES` set, reused rather than re-declared) are refused outright when named in `--status` — an error, not a silent skip. Release them via `drain --held` / `approve` / `requeue` instead.
  - **PENDING is a double-gated carve-out.** It is prunable only when `--status pending` names it explicitly *and* a single `--client` is given; it is absent from the default status set and refused outright in combination with `--all-clients`.
  - **`--client` is required unless `--all-clients` is given**, matching the tenant-boundary guarantee `clear`/`drain` get from click's `required=True` — expressed as a `UsageError` raised before any library call, since click cannot state "required, with one named override". The library layer re-checks the same condition for any non-CLI caller.
  - Age is measured from `completed_at` falling back to `created_at`. A CANCELLED row always has `completed_at` cleared to `None` by its lifecycle transition, so keying on `completed_at` alone would have made every CANCELLED row permanently unprunable.

- **Merged-PR checks route through persisted `pr_state` before falling back to a `gh` call (#975):** `reconcile()`'s pre-pass, `complete_timed_out_merged_tasks`'s `_filter_merged_candidates`, `cw doctor`'s `_check_timed_out_merged`, and `_load_monitored_prs`'s mergeable overlay now resolve a ticket's merged/mergeable verdict from the dev-queue's fresh hydrated `pr_state` (GitHub #929) first, via three new `cw.gh` helpers (`pr_state_is_fresh`, `pr_is_merged_from_state`, `resolve_merged_via_pr_state`), skipping a redundant `gh` subprocess call whenever that state is fresh under the same staleness window `cw.pr_hydrate._throttled` uses. Falls back to the existing `pr_is_merged_for_ticket` gh call when no fresh state is available; `ci_status` is left exactly as review-monitor reported it.

### Fixed

- **Event-bus followers read only appended bytes instead of the whole inbox on every poll (#1979):** `read_events()` read and fully parsed the entire `events/inbox.jsonl` on every call and applied the cursor as a *post-parse* filter, so a follower poll cost O(entire inbox) no matter how many events were actually new — including when the answer was none. Against a 17.0 MiB / 42,797-event inbox, a poll returning zero events cost 543 ms of CPU and a 17 MiB read; at the 50 ms follow interval a single follower demanded roughly twelve cores' worth of work and simply pegged one. Four daemons on one machine accumulated ~917 GiB of re-reads in ten hours, all served from page cache, which is why it presented as sustained CPU (and laptop fan) rather than disk load. `tail_events_follow` and `wait_for_event` now resolve their starting cursor to a byte offset with one full read at startup and read incrementally from there: the same zero-event poll is 3.7 us and reads nothing, and a poll carrying one new event is 12.3 us for 404 bytes. Operators who have never pruned should still run `cw event prune --keep <n>`; the read path no longer scales with history, but every other `read_events` caller still does (see #1980).

  - **Delivery is preserved across a prune, not skipped.** When the inbox is replaced or truncated the byte offset stops referring to anything, so position is re-resolved from the last delivered event id and the surviving events the follower has not seen are replayed. `prune_events` keeps a *suffix*, so a follower whose cursor was pruned away has necessarily not seen anything that survived — replaying is correct and cannot duplicate. Skipping to the new EOF would have silently dropped those events, which for `cw event wait` means a script blocked on `session.completed` hanging to its timeout and concluding the session never finished.
  - **Replacement is detected by inode, not by size.** `prune_events` rewrites via `atomic_write_text` (temp file + `Path.replace`), so a rewrite is a new inode. Size arithmetic alone cannot see a replace-then-regrow that lands above the old offset, and seeking there would land mid-line and raise `JSONDecodeError` out of a loop that only catches `KeyboardInterrupt`/`BrokenPipeError`. Bytes and identity now come from one `fstat` on the descriptor that produced them, so they cannot describe different files.
  - **A failed `stat` is not a replaced file.** Transient stat failures (permissions, a network filesystem hiccup) are reported distinctly from "absent" and leave follow state untouched, instead of being mistaken for a truncation and forcing repeated full re-resolves.
  - Scope: `read_events(since_ts=...)` callers (`board.py`'s event feed, the dispatch loop's usage-limit cohort scan) and `cw_queue_events_server.py`'s snapshot reader are unchanged and still pay a full read — tracked in #1981-#1984.

- **`load_offset_from_file` parsed the entire channel log on every call instead of reading backward from EOF (#1986):** `EventBus.load_offset_from_file` now walks backward from EOF in bounded 64 KiB chunks and stops as soon as one chunk yields a valid record, instead of reading and JSON-parsing the whole file to find `max(offset) + 1`. Because `file_lock` is a `threading.Lock` (thread-scoped, not process-scoped), two processes appending to the same channel log can interleave writes so the file is not strictly offset-monotonic in file position — the offset returned is the max over the bounded read window already pulled off disk, not the first valid record found walking backward, so a lower, stale offset can never be handed back to the next `append_event` and cause a replay. A malformed line or a line truncated mid multi-byte UTF-8 character (crash mid-write) is skipped with a warning rather than aborting the scan. Follow-ups: the sidecar offset index (#1990) and channel-log retention (#1991) are tracked separately.

## [1.43.0] - 2026-08-22

### Changed

- **auto-dev pipeline docs split into core + appendix under per-doc size caps (#1879):** all five stage docs (`.claude/commands/auto-dev-{intake,plan,impl,review,finalize}.md`) now pair a common-path core with a rare-path appendix (`auto-dev-<stage>-appendix.md`) loaded only on named trigger conditions, cutting the per-invocation context cost of every pipeline stage. Guard tests were re-pointed to follow relocated content — every previously pinned literal stays asserted at its new location (a shared `_appendix()` reader joins `_cmd()` in `tests/conftest.py`), with no assertion weakened or dropped. Common-path contract text stays in the core docs (operative rules restored where the first split cut too deep), and residual over-cap docs carry caps re-scoped to measured floor +10%, documented on the ticket. The only source change is a citation-comment refresh in `src/cw/unavailability.py` pointing the auth-failure signature mirror at its relocated appendix home; no behavior change.

## [1.42.0] - 2026-08-22

### Added

- **Dispatch loop staleness watchdog + scoped-serve starvation WARNING (#1875):** the dispatch loop now detects when a client's tick summary goes stale while pending work is stranded and pages the operator via a recurring `session.needs_attention(paused_status="dispatch_loop_stale")` signal, debounced on a fixed interval (`OrchestratorConfig.dispatch_stale_notify_interval_minutes`, default 15) rather than exponential backoff, so the page keeps recurring while the loop stays stuck instead of decaying into silence. The same interval also throttles the watchdog's own inbox scans, since each scan parses the entire events inbox. A scoped `cw dev-queue run --client <name>` serve that starves other clients of scan coverage now also logs a WARNING. `cw doctor`'s `_check_loop_liveness` was refactored to delegate to the same shared `_stale_pending_clients` predicate the watchdog uses, so the two staleness checks can no longer drift apart. See `docs/dispatch-runbook.md` for the recovery runbook.

### Fixed

- **Liveness distress reads `agent_spawn_stamp` instead of transcript pairing (#1969):** removed the generic "any pending `tool_use`" suppression from the reconcile liveness path (`_awaiting_subagent`). It was inert — under default config and every live client's `liveness_buckets_minutes`, the 30-minute suppression window and the 45-minute distress-eligibility bucket share the same clock, so distress is never evaluated while a pending `tool_use` is still inside the suppression window. Liveness distress now reads the `agent_spawn_stamp` written to `cw-context.json` directly rather than re-deriving subagent liveness from transcript `tool_use`/`tool_result` pairing.

## [1.41.0] - 2026-08-20

### Added

- **`stale_dispatch` parks now self-register a `WatchedPr` for their own blocking PR, so they can self-release (#1927):** a `stale_dispatch` park (blocked behind its own earlier, un-harvested-sentinel PR) is discovered by a live `gh pr list --head <branch>` self-check that never writes a `pr_url` onto the `TicketTask` row, so `release_stale_gated_tasks`'s Variant B cross-reference had nothing to match the park's `blocked_on_pr` against and the park could never self-release. A new `cw.reconcile.stale_dispatch_watch` pass closes the gap by registering the blocking PR as a `WatchedPr` — a store-level PR watch already hydrated every serve tick by `_hydrate_watched_prs` (RFC 0011 S2, #1154) — and wires the registration into the dispatch tick. Because the existing `register_watched_pr` dedup key (`repo`, `pr_number`, `status == "active"`) has no client dimension, registration goes through a new `register_or_adopt_watched_pr` that adopts a client-less existing watch for the same PR or, on a genuine cross-client collision, refuses to mutate and instead emits a new `WATCHED_PR_COLLISION` (`watched_pr.collision`) event naming the park's client, the PR, and the colliding watch — never a silent no-op that would leave the park permanently unreleasable.

## [1.40.0] - 2026-08-20

### Added

- **`cw guard-busy-wait` PreToolUse guard — the mechanical layer for #1944's never-busy-wait rule (#1946):** #1945 shipped the prose half (an explicit "never busy-wait" rule in `auto-dev-{plan,impl,review}.md`) after finding a headless review pass that spent 173 of its 234 `Bash` calls on `true` — a worker holding its turn open waiting on an async Agent spawn it had no blocking primitive to wait on. That pattern is worse than wasteful: ADR-0014 removed every kill timer, so the only automated stuck-worker signal left is the transcript-staleness liveness sweep, and a no-op poll loop keeps the transcript fresh enough that the spinning worker classifies as LIVE and `session.needs_attention` never fires. A new `cw guard-busy-wait` command rides the existing `"Bash"` `PreToolUse` matcher in `cw.spawn._HOOK_SETTINGS_TEMPLATE` alongside `cw guard-cwd` and blocks (exit 2, reason fed back on stderr) three shapes: a bare `true`/`:` no-op, a bare `sleep N` with no follow-on work (`sleep 5 && ./run_tests.sh` passes), and an identical command repeated past a configured threshold inside a rolling window. Fail-open throughout, mirroring `cw guard-cwd`: unreadable stdin, a missing/malformed context, a contended lock, or any unexpected error all yield a silent exit 0.

  - **Hashed, not raw, state.** The rolling window stored in `cw-context.json` holds a truncated SHA-256 of the whitespace-normalized command, never the command text — shell commands routinely embed secrets inline (`Authorization` headers, exported keys), and repeat detection needs only equality. Prior to this the file's only write precedent was a plain integer counter.
  - **Every block is observable.** A new `OrchestratorEventType.GUARD_BUSY_WAIT_BLOCKED` (`guard.busy_wait_blocked`, documented in `docs/events.md`) records the reason, the command hash, and the resolved threshold/window, following the `cw signal-stop` precedent of a hook subprocess calling `record_event`. The event write is isolated in its own `try`/`except`, separate from the classifier's fail-open wrapper: once a block is decided, a briefly-unwritable event bus must never turn it back into an allowed call.
  - **Per-lane with a global default.** `busy_wait_guard_enabled` / `_repeat_threshold` / `_window_seconds` on `OrchestratorConfig` (defaults `true` / `3` / `300`), each overridable bidirectionally per lane via the matching `LaneConfig` fields — the same shape `reap_policy` uses, not `codex_fix_loop_enabled`'s opt-in-only asymmetry. Config is re-read per hook subprocess, so an operator edit takes effect on the next Bash call with no worker restart. Documented in `config/CONFIG_REFERENCE.md`.
  - **`cw-context.json` schema v5 → v6:** adds a `lane` key. The hook runs as a bare subprocess with only that file for context — no cw session, no dev_queue row — so without the key the per-lane override would be unreachable. `null` for USER-origin sessions, which have no lane.
  - Reuses `cw.cli._hook_io._write_cw_context_locked` (extracted by #1947) as its state primitive rather than hand-rolling a parallel lock/read/write, becoming the third consumer of the discipline that module's own docstring anticipates. Also adds `tests/test_cli_hook_io.py`, closing a pre-existing gap: that module backed three hook commands with no direct test coverage of its primitives.
  - **Known limitation, deliberate:** the Bash tool's `tool_input` field names (`command`, `run_in_background`) are inferred, not captured — no Bash-tool `PreToolUse` payload exists in this repo, only the Agent-tool shape. Every read is `.get()`-based and type-checked, and an unexpected shape fails open with one loud stderr warning naming the mismatch, so a wrong inference degrades to "guard does not fire, and says so on every call" rather than "guard silently never fires". The `cw doctor` retrospective check and the progress-staleness liveness dimension the ticket also sketched stay deferred.

- **`cw review consolidate` gains envelope-integrity guards and two flags
  (#1924):** the hand-assembled consolidate envelope had no integrity check at
  all, so a duplicated diff hunk or a paraphrased evidence quote reached the
  evidence matcher as if it were the real thing. Two guards now screen every
  payload unconditionally, before any consolidation: a placeholder-diff check
  rejecting a `diff` that never carried a diff (an unresolved `<diff here>` /
  `<insert diff>` / `...` token at any length, or text under a 40-character
  floor that *also* carries no `diff --git` header — the conjunction, never
  length alone, so a real but truncated diff still passes), and a
  duplicated-hunk check rejecting the same hunk repeated for the same file,
  keyed on `(path, hunk text)` so byte-identical hunks under two different
  files stay legitimate. `--base <ref>` additionally verifies the payload's
  diff text is byte-identical to the real `git diff <ref>...<reviewed_sha>`,
  resolving the repo root from `--worktree` (falling back to the current
  directory) via a local of its own — not `resolved_worktree`, which
  `--no-tree-evidence` nulls, so the check cannot silently no-op when both
  flags are passed. `--documents-from <dir-or-glob>` reads each reviewer's
  findings document off disk instead of from an inline `documents` array (a
  path that exists and is a directory is read as `<path>/*.json`, anything
  else as a glob; matches consolidate in lexicographic filename order, and a
  `documents` field still present on the payload is ignored). Zero matches is
  valid — a round in which every reviewer failed writes no documents at all —
  but a source whose parent directory does not exist is not, and any
  unreadable, non-JSON, or schema-invalid file names itself in the error.
  `documents` is now optional on the envelope. `.claude/commands/auto-dev-review.md`,
  the sole producer, is rewired onto the new path: each `REVIEW_FINDINGS`
  block is Written verbatim to `.cw/review-findings/<role-slug>.json` rather
  than retyped into JSON, which is what made a one-word paraphrase of a
  verbatim-substring `evidence` field possible in the first place.

## [1.39.0] - 2026-08-20

### Fixed

- **#1646 agent-spawn stamp reconfirmed hollow under the async `Agent` tool; `PostToolUse:Agent` wiring removed (#1947):** replaying a live async `Agent(isolation="worktree")` spawn (session `ea2f3d42`/ticket #1902) showed `PostToolUse:Agent` fires at launch-return (`13:12:09.513Z`, paired with the `Async agent launched successfully.` tool_result) — ~3.9s after `PreToolUse:Agent` and ~3.5s *before* the harness's own `turn_duration` record still reported `pendingBackgroundAgentCount: 1`. The `agent_spawn_stamp.unresolved_count` pair balanced back to 0 while the subagent was, per the harness's own accounting, still running, so the phantom sweep's `unresolved_subagent_spawn` signal never fired for this incident (no `session.reap_proposed` event exists for it). `PostToolUse:Agent`/`cw agent-spawn-post` are removed; `cw signal-stop` (`cli/stop_hook.py`) now snapshots/clears the counter off the Stop hook payload's own `background_tasks` list instead — a signal that tracks the harness's live turn-accounting rather than a tool-call return that races ahead of it. The shared lock-then-read-then-write plumbing (`cw.cli.agent_spawn_stamp._context_lock` and friends) moved to `cw.cli._hook_io._write_cw_context_locked` so both `cw agent-spawn-pre` and `cw signal-stop` share one discipline against the same file. `cw.reconcile._shared`'s read side (`extract_unresolved_spawn_count`) is unchanged. See #1886.

- **auto-dev dispatch rules no longer assume a synchronous Agent tool (#1944):**
  the headless spawn rules in `auto-dev-{plan,impl,review,finalize}.md` were
  written against a subagent tool that ran synchronously unless given
  `run_in_background: true`. That parameter no longer exists — Agent spawns are
  asynchronous unconditionally — which left "block on each before dispatching the
  next, and do NOT end the parent turn between them" with no blocking primitive
  to use, and drove sessions to hold the turn open with no-op `Bash` calls
  instead. One observed headless review pass spent 173 of its 234 `Bash` calls on
  `true`. The rules now say to end the parent turn and resume on the spawn's
  completion notification, which is safe: in-flight subagents appear in the Stop
  hook payload's `background_tasks` as `{"type": "subagent", "status": "running",
  ...}` (verified empirically), so `cw signal-stop`'s existing deferral guard
  prevents the #175/#176 orphan. Adds an explicit never-busy-wait rule — after
  ADR-0014 removed every kill timer, the only automated stuck-worker signal is
  the transcript-staleness liveness sweep, and no-op polls keep the transcript
  fresh so a spinning worker classifies as LIVE and `SESSION_NEEDS_ATTENTION`
  never fires — and documents the parent/subagent asymmetry: a parent's
  turn-end is a pause, a subagent's is a return, so a subagent must not
  background work and then return. Also sweeps the dead Agent-tool
  `run_in_background: true` from `review.md`, `review-monitor.md`, and
  `review-sweep.md` (issue #1944 remaining-work item 2; Bash usages keep the
  parameter — it is only the Agent spawn that lost it), and marks the
  `auto-dev-finalize.md` capture-gate spawn as claude-native-only: opencode's
  FINALIZE stage consumes the same file (#1670) but has no Agent tool, Stop
  hook, or completion notifications, so it must run the capture inline.

### Added

- **Provider-overload (API 529) classifier and reconcile diagnostics (#1923):** `src/cw/unavailability.py` gains a sibling `FAMILY_PROVIDER_OVERLOAD` / `PROVIDER_UNAVAILABILITY_SIGNATURES` table and `classify_provider_unavailability()`, covering the Anthropic API 529-overload signature captured live in dev-1751. Kept separate from the existing `UNAVAILABILITY_SIGNATURES` table since that table's prose drift-guard test requires every signature appear verbatim in files scoped to git/gh subprocess failures, not API errors. The reconcile phantom sweep now surfaces this as a diagnostics-only `provider_overload_detected` field on `ReapCandidate` (DAEMON-only), reported in the `SESSION_PHANTOM_REVERTED` event payload and documented in `docs/events.md`. It carries zero routing weight — `resolve_reap_policy`, `_route_phantom_by_policy`, and `reap_policy: signal_only` are all untouched. Layer 1/3 of the #1923 SPLIT plan; retry-routing (Layer 2) split out to #1948.

- **Worker-declared provider_overload honored in Rule 5 routing (#1948):** Layer 2/3 of the #1923 SPLIT plan. `cw.dispatch.routing._route_stage_failure` (extracted from `_route_staged_decision`'s STAGE_FAILURE_STATUSES branch to stay under the PLR0912 branch ceiling) now special-cases a `blocked` status whose `blocker_reason` is `FAMILY_PROVIDER_OVERLOAD`: instead of routing to `SESSION_NEEDS_ATTENTION`/`BLOCKED_ON_USER`, the task same-stage retries — `task.stage` is left untouched (no `_stage_regress`, no pipeline boundary crossed), `task.session_id`/`task.stage_base_ref` are cleared, and the task transitions back to `PENDING` marked unproductive so it counts toward the global `unproductive_attempts` ceiling. The emitted `TICKET_REQUEUED` event carries `reason: "provider_overload_retry"` plus `session_id`/`unproductive_attempts` correlation fields, matching the sibling `finalize_regress`/`SESSION_NEEDS_ATTENTION` emissions.

## [1.38.0] - 2026-08-19

### Added

- **`resolution_consumed`/`resolution_evidence` wired into `AutoDevResult` (#1896):** the plan-stage settlement mechanism (`auto-dev-plan.md` Step 1c.0) now emits both fields on a plan-stage pause when the round settled at least one ambiguity/premise item, and `AutoDevResult` (`cw.auto_dev_result.schema`) validates them — `resolution_consumed` is a `StrictBool` rejecting coercible non-bool values, and `resolution_evidence` requires a non-empty `comment_id` and non-empty `items` list when present. `cw.dispatch.productivity`'s existing STRICT consumer, previously structurally correct but dormant per the #1750 plan's first Adopted Assumption, is now live against a real producer.

- **OpencodeExecutor extended to all auto-dev stages (#1669):** the
  opencode backend previously supported FINALIZE only; it now handles PLAN,
  IMPL, REVIEW, and FINALIZE. FINALIZE keeps its `auto-dev-finalize.md`
  command-file prompt (the one stage validated backend-neutral, #1670 R6),
  now resolved worktree-first (the git-tracked authoritative copy) with a
  `~/.claude/commands/` fallback for client worktrees. PLAN/IMPL/REVIEW get
  self-contained prompts carrying each stage's essential headless contract —
  their command files require Claude Code-only machinery (Agent/Skill tools,
  `$CW_SESSION`, hook-written `.claude/cw-context.json`) an opencode
  subprocess cannot execute. Every opencode failure sentinel now carries the
  dispatched stage's own `stage_reached` entry marker
  (`stage_entry_marker`), so a PLAN-stage failure no longer reads as a
  later-stage self-escalation that walks the task pointer past planning.
  Three headless-wiring fixes make opencode functional in fire-and-forget
  dispatch: `TMPDIR` added to `_ENV_ALLOWLIST` (tempfile calls in
  gh/git/python were failing silently), `--auto` flag added to `build_argv`
  (permission prompts were hanging with no TTY), and command-file resolution
  to absolute paths. `SLACK_MCP_CLIENT_ID` and `SLACK_MCP_CLIENT_SECRET`
  added to `_ENV_ALLOWLIST` so Slack MCP OAuth succeeds in the subprocess
  env.

## [1.37.0] - 2026-08-19

### Added

- **Claim-time disk-pressure preflight gate for dispatch (#1887):** dispatch
  now checks free space on a client's worktree-base mount (via
  `cw.disk.check_disk_usage`, a `shutil.disk_usage` probe that walks up to
  the nearest existing ancestor) as a third preflight gate, between the
  SSH-agent-key gate and the freshness gate. When free space drops below
  `OrchestratorConfig.disk_pressure_min_free_gb` (default 5.0 GB), the
  client is held `PENDING` for the tick with `skip_reason=disk_pressure_gate`
  instead of spawning a session onto a filling disk. The probe fails open on
  `OSError`, mirroring the freshness gate, and
  `disk_pressure_gate_enabled=False` is the operator escape hatch; each
  bypass records `gate.disk_pressure_bypassed`, forwarded to the operator
  channel by default.

- **Variant B gate-release predicate extended to `stale_dispatch` parks
  (#1902):** `release_stale_gated_tasks`'s cross-reference scan now also
  recognizes a `stale_dispatch`/`pr_already_open` park (alongside the
  existing `merge_gate_blocked`/`prior_pipeline_pr_open` case) as eligible
  for auto-release once its blocking PR merges. This is groundwork only: no
  production code path yet populates a store row's `pr_url` for the
  `stale_dispatch` producer, so the new branch is unit-test-reachable but
  production-unreachable until the independent PR-state source in #1927
  lands — the ticket's literal "self-releases once merged" acceptance
  criterion is not yet satisfied by this diff alone.

### Fixed

- **`--aiderignore` blocks non-manifest files from aider's reflection-loop
  echo re-adds (#1915):** aider's reflection loop rescans the model's own
  reply text on every round, independently of the `--message`/`--read`
  split #1905 closed, so an excluded path echoed in reasoning prose could
  still get auto-confirmed back into the chat under `--yes-always`. `cw`
  now materializes a `.cw/aiderignore` blocking every git-tracked file the
  plan's `## Files Modified` manifest doesn't name (folding in and negating
  against any pre-existing worktree `.aiderignore` so a client repo's own
  patterns can't shadow a manifest path), threads it through
  `_local_preflight`/`spawn` as `--aiderignore`, so an excluded file is
  never addable in the first place.

- **Fence-aware `## Files Modified` heading matcher in the scope-conformance
  gate (#1917):** `check_plan_scope_conformance.py`'s `_parse_files_modified`
  previously matched the first `## Files` heading line-by-line with no fence
  tracking, so a plan illustrating a fixture `## Files Modified` heading
  inside a fenced code block earlier in the document was parsed as the real
  enumeration — see #1905's impl-gate false positive. Both this script and
  its mirrored copy (`src/cw/plan_files.py::parse_plan_files_modified`) now
  skip lines inside fenced code blocks (``` and `~~~`, including indented
  fence markers) before searching for the heading.

## [1.36.0] - 2026-08-18

### Added

- **Per-lane attempt ceiling for dispatch and concierge (#1751):** dispatch's
  claim path and reconcile's concierge recovery recipes previously enforced
  only the single global `dispatch.attempt_ceiling`. Adds
  `LaneConfig.attempt_ceiling` and `resolve_attempt_ceiling`, which resolve a
  per-lane override before falling back to the global default, so individual
  lanes can carry their own attempt budget without disturbing the fleet-wide
  ceiling.

- **`cw spawn close --requeue` (#1889):** folds
  `cw dev-queue requeue ... --from-cancelled` into `cw spawn close`, so
  closing a confirmed-dead session whose `claude --bg` async-completion
  wakeup never arrived and requeuing its ticket back to PENDING at its
  current stage is one command instead of two separate ones run in sequence.

### Fixed

- **Headless aider no longer stalls silently on a missing-file free-text ask
  (#1905):** three related defects in `LocalExecutor`. (1) `build_argv` passed
  no `--file` flags at all, so which files entered aider's chat was decided
  entirely by aider's own path-mention heuristic; the plan's `## Files
  Modified` manifest is now parsed (`cw.plan_files.parse_plan_files_modified`,
  mirroring `.claude/scripts/check_plan_scope_conformance.py`) and threaded
  through pre-flight into one `--file` flag per planned path — a plan with no
  manifest section still falls back to the previous behaviour. (2) The full
  plan and ticket prose used to be embedded in `--message`, which is the exact
  text aider scans for path mentions, so a plan's own "EXPLICITLY OUT OF SCOPE"
  list and its touch-point citations force-added under `--yes` precisely the
  files they named as untouchable; that content is now materialised to
  `.cw/task_context.md` and handed to aider via `--read`, whose content bypasses
  the mention scan, while `--message` carries only a fixed, path-free
  instruction. (3) A run that ended with the model asking for a file to be
  added to the chat, instead of emitting edits, was reported as the generic
  retryable `aider_no_output`; it now gets the distinct, non-retryable
  `blocker.reason` `aider_file_request_unanswered` so the disposition is
  self-diagnosing and parks for a human instead of re-dispatching into the same
  stall.

- **A requeue-to-impl refusal message no longer claims a non-GitHub tracker
  was checked when it wasn't (#1906):** `requeue.py`'s impl-bypass plan-
  availability guard called `fetch_approved_plan_comment` (GitHub-only)
  unconditionally as its tracker fallback, so a Linear-tracked (or other
  non-GitHub) ticket's requeue-to-impl refusal wrongly told the operator "no
  reviewed plan comment ... was found on the tracker" even though the
  tracker was never actually queried, and directed them to re-run Stage 1
  when an approved plan may already be posted there. The guard now resolves
  the client's tracker first: it still fail-opens (attempts the GitHub fetch)
  when the tracker is unresolvable, but skips the call and returns an honest,
  tracker-aware refusal message when the tracker is positively known to be
  non-GitHub — pointing the operator at tracker-side plan recovery instead of
  a redundant Stage 1 rerun.

- **A usage-limit-only attempt history no longer reads as a legitimate
  first-stage ship (#1631):** reconcile's timed-out-merged backstop refused to
  auto-complete a PENDING row only when `attempts == spawn_error_count`, but
  the two counters move asymmetrically on the `UsageLimitError` revert path —
  `attempts` increments at claim time while `spawn_error_count` deliberately
  does not (`stamp_backoff=False`, so a usage limit is never charged as a spawn
  error against #868's fleet-wide backoff). A row whose every attempt died that
  way therefore looked byte-identical on the task record to one that genuinely
  ran, shipped and timed out inside its first pipeline stage (both carry
  `stage_high_water is None`), and was silently marked `shipped` off a PR it
  never opened. Adds `TicketTask.ever_spawned` (dev-queue schema v33), stamped
  `True` at the single spawn-success seam in `dispatch/claim.py`, seeded
  `False` at the single true-new-task constructor (`cw dev-queue add`), and
  OR'd into `_is_never_claimed`'s guard. The field is durable — no requeue,
  regress, revert or retry clears it — and both the model default and the
  migration fill are `True` (fail-open): a legacy row carries no record of its
  spawn history, and retroactively refusing a legitimate completion would be
  worse than the bug. The `SESSION_NEEDS_ATTENTION` breadcrumb now names which
  of the two refusal causes fired instead of unconditionally blaming the
  spawn-error path. The usage-limit back-off mechanism itself is unchanged.

## [1.35.0] - 2026-08-17

### Changed

- **The global dispatch attempt ceiling now counts unproductive claims, not
  every claim (#1750):** the ceiling compared raw `task.attempts`, so a ticket
  making genuine forward progress burned the same budget as a crashloop —
  #1727 reached 9 of 10 attempts mid-pipeline after a run of legitimate stage
  claims that each produced commits or real review findings, staying alive
  only via a temporary ceiling override. Adds `TicketTask.unproductive_attempts`
  (dev-queue schema v32) and moves the ceiling to it at all four call sites
  (`dispatch/claim.py`'s two claim paths, `reconcile/concierge.py`'s recipe 1
  and recipe 2 `refused_ceiling`). `transition_task_status` gains a
  keyword-only `unproductive: bool = True` and charges the counter on a
  genuine RUNNING exit only; the default means every crash/phantom/stalled/
  wedge revert still counts with no code change. A claim is productive when it
  pushed commits or surfaced real review findings — classified by the new
  schema-owned `cw.dispatch.productivity` module, which both the routing and
  reconcile paths share. Stage advances and regresses are productive by
  construction via hardcodes at `_advance_task_pointer`/`_stage_regress`, as
  are `no_op` completions, terminal-stage completions, merged-PR crash
  salvages, and the mechanically-rejected-MUST_FIX park (a reviewer
  malfunction the ticket is not charged for). Every charge decision is
  recorded on the existing `task.transition` event via new
  `unproductive_attempts` and `unproductive_charge` payload keys. The #756
  per-stage `validation_failed` cap deliberately still reads raw `attempts`.
  The #1653 crashloop the ceiling exists to stop is still caught at exactly
  the same rate. The "consumed an operator resolution" productivity signal is
  wired in the schema (`ClaimEvidence.resolution_consumed`) but its producer
  (sentinel emission of `resolution_consumed`/`resolution_evidence`) is not —
  a plan-stage clarification round-trip is still charged as unproductive until
  the producer ships in the #1896 fast-follow, so the N-round-trip guarantee
  is not yet general for that case.

### Added

- **Dispatch now gates on an already-open PR for PLAN/IMPL-stage tickets, with
  a new `stale_dispatch` terminal status (#1862):** a ticket could be
  re-dispatched into PLAN or IMPL while a PR from a prior attempt was still
  open, producing duplicate work and duplicate PRs. Adds a pre-dispatch
  open-PR probe (`src/cw/dispatch/pr_gate.py`) backed by an
  `OpenPrProbeCache` sidecar so repeated ticks don't re-query GitHub for the
  same ticket, gated by the new `OrchestratorConfig.pr_gate_enabled` escape
  hatch (default enabled, mirroring `ssh_key_gate_enabled`) and skipped
  outright when a client has no free dispatch slots. The probe loop caps
  itself at 20 open-PR checks per tick and batches its sidecar writes rather
  than persisting one at a time. Detecting an open PR routes the ticket to
  the new `stale_dispatch` terminal status instead of dispatching a
  duplicate; recovery is via `cw dev-queue requeue <ticket> -c <client>`,
  documented in `docs/dispatch-runbook.md` and `docs/session-disposition.md`.

- **`SESSION_NEEDS_ATTENTION` now re-fires on a debounced cadence for
  sessions latched at the top staleness bucket (#1858):** a session
  saturated at `STALE_45M` previously fired the operator distress signal
  exactly once at the bucket crossing and then went quiet forever, so a
  session stuck there for hours produced no further signal. The liveness
  detect pass gains a second candidate kind — a level-detector for a
  session still latched at `STALE_45M` whose renotify debounce window has
  elapsed — alongside the existing edge-detector for bucket crossings.
  Distress is re-evaluated fresh on every renotify check rather than
  latched from the initial fire, and `Session.liveness_attention_next_eligible_at`
  (schema v18, with the new `OrchestratorConfig.liveness_attention_renotify_interval_minutes`
  knob, default 60) is cleared on recovery below `STALE_45M`. Every re-fire
  carries a fresh `renotify_marker` in its `SESSION_NEEDS_ATTENTION` payload,
  fed through a `_terminal_dedup_key` widened to a renotify-marker-aware
  4-tuple, so `cw event tail --dedup-terminal` shows each re-fire as a
  distinct row instead of collapsing it with the original.

- **Cross-round adjudication memory for codex review (#1838):** an operator
  adjudication settled in one review round was forgotten by the next, so
  already-rejected findings kept coming back. Adds the durable
  `TicketTask.finding_dispositions` ledger (dev-queue schema v31), keyed by
  `cw.review_debt.fingerprint_v1`, fed from the ticket thread's
  `REVIEW-FINDING-DISPOSITIONS` operator marker and applied by the codex
  review context/verdict path so settled findings are suppressed on later
  rounds. The field deliberately has no clear site: unlike the per-arrival
  markers (`regressed_into_stage`, `pending_operator_comment`), a settled
  adjudication is a durable fact about the ticket.

- **Stale-gate detection for dev-queue tasks parked behind a cleared PR gate
  (#1713):** dev-queue rows blocked behind a merge/CI gate (their own PR, or
  a different ticket's PR ahead of them in the pipeline) never observed that
  gate clearing — `hydrate_pr_states` emitted `pr.merged` events every tick,
  but nothing consumed them against dev-queue task state. Adds
  `ReapReason.STALE_GATE`, a `stale_gate_detected_at` task field, and a new
  `release_stale_gated_tasks` reconcile pass wired into the dispatch loop
  that re-validates both blocking variants (own-PR "merge_pending"/
  "automerge_not_armed", and cross-ticket "merge_gate_blocked") and, under
  `ReapPolicy.AUTO`, releases the task (own-PR case completes it, blocking-PR
  case requeues it to PENDING). `SESSION_REAP_PROPOSED` fires on every
  detection regardless of policy, per ADR-0006 precedent; `SIGNAL_ONLY`
  (default) only stamps the detection timestamp.

- **Accepted-limitation decision record for the no-sentinel regress-marker
  gap (#1801):** `TicketTask.regressed_into_stage` (#1794) does not survive
  a spawn that dies before ever emitting a sentinel — the marker is
  consumed and cleared at spawn time (`dispatch/claim.py`), well before any
  reconcile reap could observe the death. Evaluated changing the clear to a
  sentinel-gated one and rejected it: it would fragment the shared
  `_stage_regress` seam this field co-stamps alongside
  `pending_operator_comment`/`finalize_regress_branch_head`, and it
  reintroduces the same false-negative shape at the impl guard's early
  `blocked`-exit path. No behavior changed — this documents the accepted
  gap (comments in `src/cw/models/tasks.py`, `dispatch/claim.py`,
  `.claude/commands/auto-dev-impl.md`, `docs/dispatch-runbook.md`) and adds
  characterization tests pinning that reconcile's reap path never touches
  the field and that the second post-death spawn still carries no regress
  signal.

- **Codex review findings, treadmill/convergence tracking, and review debt
  (#1837):** extends `cw.review_findings` and `cw.codex_fix_loop` with
  delta-per-fix-cycle review handling, and adds two new modules —
  `cw.review_debt` (review-debt tracking) and
  `cw.codex_fix_loop_convergence` (fix-loop convergence/treadmill
  detection) — plus supporting changes to the `cw.codex_review` package
  and `cw.models.enums`.

- **`empty_diff_blocked` sentinel status for zero-commit branches
  (#1870):** an `/auto-dev` branch that reaches IMPL/REVIEW exit — or the
  dispatch loop's own empty-diff gate — with zero commits ahead of
  `origin/<default_branch>` previously had no dedicated terminal status,
  so it was liable to be mislabeled `crashed` and re-dispatched onto the
  same empty branch. Adds the `empty_diff_blocked` status (schema v6,
  accepted under all supported versions during rollout) plus
  `EMPTY_DIFF_BLOCKER_REASON` (`empty_diff_no_commits`), wires it into
  `STAGE_FAILURE_STATUSES`, `SALVAGE_TERMINAL_STATUSES`, and
  `_TERMINAL_REJECT_STATUSES`, adds `cw.branch_ahead.commits_ahead_of_default`
  to measure the diff, adds a dispatch-level empty-diff gate, exits
  `empty_diff_blocked` from the clean review-synthesis path, and classifies
  it in `wait` exit codes and the monitor. Documented across the headless
  contract and the producer skills (`auto-dev-impl`, `auto-dev-review`,
  `auto-dev`).

### Fixed

- **`cw queue peek`'s STOP/WAIT/PEEK ladder read raw `attempts`, disagreeing
  with the dispatch admission gate's #1750 signal (#1768):** #1750 moved the
  admission gate's ceiling check to `TicketTask.unproductive_attempts`
  (charged only on a claim that exits RUNNING with no evidence of progress),
  but `queue_peek.py` was deliberately left on raw `attempts` at the time —
  so a ticket at 12 raw attempts with 0 unproductive attempts (the #1727
  all-productive shape) was admission-gate-healthy yet advised **STOP —
  systemic** by `cw queue peek`, exactly when an operator is deciding
  whether to kill a session. `_score_session`'s STOP-by-attempt-count branch,
  `recommend()`, and `format_row()` now read `unproductive_attempts` instead
  (renamed `STOP_ATTEMPTS_MIN` to `STOP_UNPRODUCTIVE_ATTEMPTS_MIN`, same
  threshold of 3); raw `attempts` remains on the row as display-only data.

- **`cw review adjudicate --deferred-findings-out` overwrote the prior
  round's record instead of merging into it (#1840):** every call rendered
  only its own round's applied adjudications and atomically full-replaced
  the target file, so a second call in one Stage 3 pass silently dropped
  the first call's entries. `review_adjudication.py` gains stamped
  `round`/`recorded_at` fields (both optional, so a legacy pre-#1840 entry
  parses identically to an unstamped one), a merge that dedupes new
  entries only against prior entries by a wider fingerprint (never against
  each other within the same round, which previously collapsed two
  distinct findings with the same templated text into one and silently
  dropped one from the audit trail), and a `parse_deferred_findings_md`
  that fails closed on its own durable output rather than swallowing a
  parse error. `cli/review.py` now reads and merges prior content before
  re-rendering. The reject-entry placeholder severity constant was also
  promoted to the public `REJECTED_ENTRY_SEVERITY` so `cli/review.py`
  stops reaching across the module's private-by-convention boundary.

- **`prior_attempts_summary` leaked prior-attempt failure summaries across
  clients sharing a ticket number (#1839):** `_collect_prior_attempts_summary`
  filtered the shared `sessions.json` by `ticket_id` alone, so two clients
  dispatching the same ticket number (e.g. ticket 47 in both `review-bingo`
  and `definitely-not-digimon`) had their prior-attempt failure summaries
  cross-contaminated in the next retry's `cw-context.json`. Added a required
  `client` kwarg and `s.client == client` to the filter, mirroring the
  existing `(client, ticket_id)` predicate already used by
  `concierge._find_session_for_ticket`.

- **Codex-subsystem `make_blocked()` call sites silently borrowed
  LocalExecutor's `next_actions` label instead of the Codex-review one
  (#1842):** `#1835` fixed this for the 4 call sites in
  `cw.codex_review._verdict`, but 6 more sites — 2 in `executor.py`'s
  `CodexExecutor.spawn`, 1 in `codex_background.py`, and 3 in
  `codex_fix_loop.py` — still called raw `local_runner.make_blocked()` and
  either explicitly passed `next_actions=_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS`
  or silently defaulted to the LocalExecutor-specific label, the same
  N-patched-sites shape #1835 left behind. Added `make_codex_blocked()` — a
  thin wrapper around `make_blocked()` that permanently bakes in the correct
  `next_actions` and takes no override — and migrated all 10 Codex-subsystem
  call sites onto it, so every future Codex call site inherits the right
  label by construction instead of remembering to pass it. LocalExecutor/
  aider and OpencodeExecutor call sites are unchanged.

- **`/prep-pr`'s default Python quality gates didn't include `ruff format`
  (#1867):** `ECOSYSTEM_GATES["pyproject.toml"]` in
  `.claude/scripts/prep_pr_state.py` ran `ruff check`, `mypy`, and `pytest`
  before PR creation but never checked formatting — a client repo with no
  `## Quality Gates` override in its own `CLAUDE.md` could land a PR with
  unformatted code that CI's separate `ruff format --check` gate would then
  reject (the review-bingo-hub incident, #45/#48, PRs #52/#57). Added a
  `ruff-format` `Gate` entry (`uv run ruff format --check .`, autofix `uv run
  ruff format .`) immediately after the existing `ruff` entry, so the
  fail-fast ruff-family checks run before `mypy`/`pytest`. Repos needing a
  scoped or custom format command already override via the CLAUDE.md
  `## Quality Gates` section — no change needed to that merge logic.

- **Reviewer `schema_mismatch` on `no_diff_anchor: null` (#1817 regression):
  `Finding.no_diff_anchor` was added as `bool = False` without a
  `mode="before"` None-normalizer, unlike `detail`/`findings` on
  `ReviewerFindingsDocument`. The OpenAI strict-schema transform
  (`to_openai_strict_schema`) makes it nullable+required, so `codex exec
  --output-schema` faithfully emits `"no_diff_anchor": null` on every
  finding that doesn't use the #1817 no-diff-anchor marker — and
  `ReviewerFindingsDocument.model_validate()` rejected `null` for a `bool`
  field, classifying the entire reviewer document as `schema_mismatch`.
  Every reviewer role with ≥1 finding failed. Added
  `_null_no_diff_anchor_to_default` mirroring the existing
  `_null_detail_to_default` / `_null_findings_to_default` pattern, plus a
  round-trip test that would have caught the gap at #1817 time.

## [1.34.0] - 2026-08-13

### Added

- **`cw dev-queue add --stage <plan|impl|review|finalize>` (#1682):** a
  removed row previously had no direct path back onto the queue at a
  specific stage — the only recovery was `add` → `cancel` → `requeue
  --from-cancelled --stage <x>`. `add --stage` closes that gap, reusing
  `requeue --stage`'s exact vocabulary (now a shared `_STAGE_CHOICES`
  constant) and its per-client pipeline-membership check (now a shared
  `_validate_stage_in_pipeline` helper in `cw.dev_queue.crud`, called by both
  `add_ticket` and `_apply_requeue_stage`). An unrecognized `--stage` value
  fails loudly at Click's parse step — exit code 2, no row inserted, no
  silent fallback to the default stage. Enqueuing off-`plan` also stamps
  `TicketTask.stage_high_water` (matching what the 3-step workaround already
  produced) and adds `"stage"` to the `TICKET_ENQUEUED` event payload.
  Omitting the flag preserves today's default behavior exactly. See
  `docs/dispatch-runbook.md` §2.

- **Unresolved sub-agent spawns are stamped, detected, and routed to a
  terminal disposition (#1646):** a worker that dies (or pauses forever)
  mid-spawn was invisible to every transcript-based signal — no terminal
  sentinel, no `tool_result`, just a surface that stops — and used to land
  under the generic `phantom_surface` disposition, indistinguishable from a
  clean, harmless crash. `spawn._write_hook_context` now seeds an
  `agent_spawn_stamp` counter into the worktree's `.claude/cw-context.json`
  (schema v5); new `cw agent-spawn-pre`/`cw agent-spawn-post` hooks
  increment/decrement it around each sub-agent spawn (matched on the
  empirically-captured `Agent`/`Task` tool names), and the phantom sweep
  reads the counter to stamp `_UNRESOLVED_SUBAGENT_SPAWN_REASON` instead —
  overriding `reap_policy: auto` and routing ticket-less crashes straight to
  a terminal state rather than an unresolvable park. See
  `docs/session-disposition.md` §6b.

- **`cw dev-queue status` distinguishes a dead dispatch loop from a busy one
  (#1742):** a stale tick alone could not tell "the loop crashed — restart it"
  from "the loop is alive and an executor is mid-review — leave it alone", and
  both rendered as `[STALE — no tick in Ns]`. The dispatch-side codex worker
  now records a transient `ExecutorBlockedMarker` in the `dispatch_state.json`
  sidecar for the duration of a review, so `cw dev-queue status` renders
  `[BLOCKED — codex review, ticket 1723, 449s]` instead and `cw doctor`
  suppresses its `loop-liveness` warning. Markers are wiped at dispatch-loop
  boot — a review's daemon thread never outlives its process, so any marker
  surviving a restart is orphaned by construction.

- **`codex_review` gets its own blocked `next_actions` label (#1835):** added
  an optional `next_actions` override to `local_runner.make_blocked`, and a
  new `_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS` constant so `codex_review`'s four
  blocked-result call sites no longer inherit `local_runner`'s
  LocalExecutor-specific `user_resolve_local_executor_failure` default. A
  Codex CLI subprocess failure was previously mislabeled as a
  LocalExecutor/aider failure, costing a full transcript dig to diagnose.

### Fixed

- **Review health gate no longer parks clean work on Test Reviewer's
  read-only-sandbox degradation (#1856):** `_derive_health` treated any
  reviewer document with `status != "ok"` as reason to downgrade health to
  `EXIT_FOR_HUMAN_REVIEW`, including a Test Reviewer document that
  self-reports `status="degraded"` because it can never start pytest under
  codex review's unconditionally read-only sandbox (`_roles.py`'s
  `--sandbox read-only`, the MUST_FIX 4 remedy from #1236) — a structural
  limitation true on every ticket, not a signal about the diff under review.
  `_derive_health` now excludes exactly the `("Test Reviewer", "degraded")`
  pair from its confidence computation via the new
  `_is_environment_muted_degradation` predicate; a Test Reviewer
  `status="failed"` document, or a `"degraded"` document from any other
  role, still downgrades health and still parks. Real test verification is
  unaffected: the IMPL-stage worker and CI both run the actual test suite
  elsewhere in the pipeline — the codex Test Reviewer was never capable of
  running tests itself, on any ticket.

- **Codex fix-cycle retries its commit once after a pre-commit hook rewrites
  files (#1855):** a repo-local pre-commit hook that reformats staged files
  (ruff-format, black, prettier) exits non-zero on the run where it changes
  something — standard "hook modified files, nothing was committed" behavior.
  `_commit_fix_cycle` now re-stages and retries the commit exactly once before
  giving up, so a correct, fully-written fix is no longer stranded uncommitted
  in the worktree. A second failure still surfaces as the same
  `CalledProcessError`/`codex_error` as before — no regression.

- **Codex model-capacity errors are retried instead of parking the ticket
  (#1836):** a `codex exec` reviewer role that failed with `{"type":
  "turn.failed","error":{"message":"Selected model is at capacity. Please try
  a different model."}}` (exit 1) parked the ticket `blocked_on_user` — a
  definitionally transient provider blip needing an operator to un-stick it.
  Root cause: `_classify_codex_failure` maps every nonzero exit to
  `nonzero_exit` → `CODEX_ERROR`, and only `CODEX_TIMEOUT` /
  `CODEX_BUDGET_EXHAUSTED` were in `_TRANSIENT_FAILURE_REASONS`, the set that
  drives `Blocker.retry_eligible`. `_run_codex_role` now sniffs the terminal
  `turn.failed` event's `error.message` (via the new
  `_extract_terminal_error_message`) for the narrow, case-insensitive `at
  capacity` marker and overrides the coarse reason to the new, transient
  `CODEX_MODEL_CAPACITY`, so reconcile self-heals the role. Only the coarse
  reason changes: the fine-grained `ExecutorFailureCategory` stays
  `nonzero_exit`, so the persisted diagnostics bundle and every other
  consumer of the shared taxonomy are untouched, and any nonzero exit without
  that exact phrasing still parks as `CODEX_ERROR`. `retry_eligible` is now
  transient-derived on both the zero-documents *and* partial-review
  (`CODEX_REVIEW_PARTIAL`) dispositions — a capacity blip hitting one role
  while others still produced documents (the likelier shape for a
  concurrently-dispatched review) no longer falls back to non-retry-eligible.

- **`cw queue peek`'s STOP-by-age reason splits "approaches" vs "exceeded"
  wording (#1795):** the STOP-age message now says `age Nmin approaches
  60-min timeout` while `age_min` is still below the 60-min ceiling
  (`STOP_CEILING_MIN`), and `age Nmin exceeded 60-min timeout` once at or
  past it — previously the text always said "approaches" even after a
  session blew well past the ceiling. The `cw-queue-peek` and `cw-fanout`
  skill docs were also corrected: the liveness-signal wording now describes
  idle time since the last **parsed transcript record** (what `idle_min`
  reports), not file `mtime`, which can advance after a session has gone
  silent and falsely read as "live."

- **Infra-only CANCELLED/STARTUP_FAILURE checkruns no longer flip `ci_ok`
  to `False` (#1684):** `_summarize_status_checks` in `src/cw/pr_hydrate.py`
  now treats a CANCELLED or STARTUP_FAILURE conclusion as `ci_ok` when every
  other checkrun on the PR passed — a pure GitHub-infra outage (e.g. a runner
  cancellation) was previously indistinguishable from a real code failure,
  which wrongly fired the `ci_failing` attention state, dispatched an
  `auto_fix_ci` session, and paged the operator for an outage that needed no
  code change.

- **Release-tag commit-subject contract documented, and `scripts/release.sh`
  now guards it (#1707):** the two release-tagging paths —
  `.github/workflows/release-tag.yml` (automatic) and `scripts/release.sh`
  (manual) — shared a machine-parsed commit-subject contract that only the
  workflow enforced; `docs/release-playbook.md` never mentioned the workflow
  existed. `scripts/release.sh` gains a pre-flight guard (byte-identical
  regex, pinned by an anti-drift test; opt-out via
  `RELEASE_SH_SKIP_SUBJECT_GUARD=1`) that catches a mis-shaped subject before
  the manual path can silently compensate for a failing automated run, and
  the playbook now documents both paths and the contract explicitly.

- **`release-tag.yml`'s automated release path never closed
  `dispatch-guard.yml`'s `dispatch-drift` issues — the closer step only
  existed in `release.yml`'s manual-tag path (#1799):** `release.yml`'s
  `release` job carries a "Close dispatch-drift issues" step gated on
  `github.ref_name`, which is only meaningful for its `push: tags: ['v*']`
  trigger. `release-tag.yml` — the workflow that actually creates the tag and
  release on every `chore(release):` merge to `main` — had no equivalent, so
  issues `dispatch-guard.yml` opened sat open indefinitely on the automated
  path. `tag-release` gains its own closer step (same `gh issue list`/`gh
  issue close` body, `RELEASE_TAG` built as `v${{ steps.guard.outputs.version
  }}` per this file's own tag-naming convention) plus `issues: write`
  permission, and "Dry-run summary" now reports how many `dispatch-drift`
  issues a real run would close. `release.yml`'s copy is left in place —
  idempotent and still correct for the manual-tag path.

## [1.33.0] - 2026-08-11

### Fixed

- **A MUST_FIX finding whose remedy is outside the diff now has an
  operator-actionable route instead of being silently dropped (#1817):** a
  reviewer finding whose fix is not a code change at all — an acceptance
  criterion demanding a follow-up ticket that was never filed (#1764) — had no
  honest way to be expressed. Reviewers invented a fake `file` value, which
  `_classify_finding` then mechanically rejected as `unknown_file`, routing a
  genuine MUST_FIX into #1714's operator park behind an anchor nobody could
  trust. `Finding` gains an explicit `no_diff_anchor` marker (with `file`
  pinned to the literal `"N/A"` and line anchors rejected outright), and
  `_classify_finding` short-circuits to acceptance on it before any anchoring
  check runs. `Disposition` gains `"operator_actionable"` and
  `AdjudicationOutcome` gains `"operator_action"` mapped to it — a genuine
  recorded decision that stops blocking the verdict, scoped to `MUST_FIX`
  severity at the model so a SHOULD_FIX cannot regain the route through a
  prose-only edit. `.claude/commands/auto-dev-review.md` declares a fourth
  adjudication bucket, a `## Operator-Actionable Review Findings` tracker
  checklist rule triggered by the adjudication entry (not by the exit reason),
  and a `blocker.reason: "review_operator_actionable"` override wired at
  Step 3c. A finding that is *also* NON_DEFERRABLE never reaches the new
  bucket — it keeps exiting `plan_deviation` — so that exit is folded into the
  #1815 blocking-findings comment rule as a third trigger site, closing the
  one blocked-exit door that rule did not cover. `auto-dev.md`,
  `auto-dev-plan.md` and `docs/headless-contract.md` are updated to match.
- **`plan_unreviewable`/`plan_unsound`/`review_blocked` blocked exits now post
  their MUST_FIX finding(s) to the tracker (#1815):** these three headless
  exits carried the blocking finding(s) only inside the `blocked` sentinel's
  structured payload — no tracker comment was ever posted, so the next round
  (or a human triaging the ticket) had no visibility into *why* the plan or
  review was rejected without digging through the session transcript.
  `.claude/commands/auto-dev-plan.md` and `.claude/commands/auto-dev-review.md`
  now declare a shared `## Blocking Review Findings` header — the same
  greppable-fixed-header idiom `## Pending Verification Scan` already uses
  for the Step 1c park exits (#1650) — and post the persisting station's
  finding(s) verbatim before exiting. `auto-dev.md`'s decision tables and
  `docs/headless-contract.md` are updated to note the new comment.
- **A persisted cycle verdict snapshot no longer disagrees silently with the
  reported blocker (#1763):** the fix loop writes one
  `cycleN-review-verdict.json` per cycle (#1739), but nothing on disk said
  which one actually backed the returned `Blocker.details` — so an operator
  opening `cycle0-review-verdict.json` "by habit" read a legitimately-empty
  `rejected_must_fix` while the blocker cited a MUST_FIX that a later cycle's
  re-review mechanically rejected (#1729). `ReviewVerdict` gains an in-band
  `is_terminal_snapshot` marker: each per-cycle persist stamps it `false`, and
  each true fix-loop exit path re-writes exactly the one file it rendered its
  details from with `true`, so at most one snapshot per session ever reads
  terminal. The `friction_highlights` pointer now also names the specific
  snapshot filename instead of only the diagnostics bundle directory.
  `docs/session-disposition.md` records the reading rule as Gotcha 4.
- **`session_inspect` emits the full `Session` field set instead of a
  hand-maintained subset (#1624):** the human-readable session detail view
  now derives its displayed fields from `Session.model_dump()` rather than a
  drift-prone, hand-maintained field list — new `Session` fields
  automatically appear in `session_inspect` output without a matching code
  change.

- **Degraded/failed reviewer verdict without a stated reason is now a
  contract violation (#1806):** `ReviewerFindingsDocument` rejects
  `status="degraded"`/`status="failed"` with an empty or missing
  `detail` at parse time — closing the gap #1775 could not reach (it can
  only persist a reason that exists). A reviewer that self-reports
  degraded with no reason is now treated the same as any other
  malformed output: rejected at the parse boundary and surfaced as a
  blocked review (`CODEX_REVIEW_PARTIAL`/`CODEX_REVIEW_UNPARSEABLE` on
  the codex path, a hard `cw review consolidate` failure on the
  Claude-native path) rather than a spuriously clean `status="ok"`-
  looking pass. The reviewer output contract in
  `.claude/commands/auto-dev-review.md` and the codex adapter's
  `_OUTPUT_SCHEMA_RULES` now state the reason requirement explicitly.

### Added

- **Structured, content-anchored voided-findings suppression seam
  (#1814):** review findings can now be explicitly voided (rather than
  silently dropped) via a new `VoidedFinding` model and
  `review.finding_voided` event, and the codex review path consults voided
  findings so a previously-voided finding is suppressed on re-review by
  content fingerprint rather than by line anchor (which shifts across
  diffs). `cw review check-voided` exposes the suppression decision as a
  CLI command, and ADR-0015 records why the fingerprint is
  content-anchored. Fixes a latent bug where diff markers (`+`/`-`) were
  stripped from void-fingerprint evidence, weakening the fingerprint match.

- **REVIEW-stage requeues deliver live operator comments to codex-backend
  reviewers (#1730):** when a fresh operator comment triggers a REVIEW-stage
  requeue, the codex backend now receives that comment's content directly
  instead of re-reviewing a stale snapshot. If delivery to the backend can't
  be completed, `TicketTask.pending_operator_comment` marks the task so the
  gap degrades loudly (a `requeue.review_delivery_degraded` event) rather than
  silently reviewing without the operator's input. `gh.fetch_issue_comments`
  is now public to support the fetch path.

- **`branch_freshness` ticket-branch staleness probe closes both REVIEW approve
  paths against a stale branch (#1823):** REVIEW-scoped approvals no longer
  advance a task whose ticket branch has drifted behind its tracked base
  without first routing through the branch-staleness park — both approve paths
  (the direct approve and the walk-path approve) are now closed against it, not
  just one. The REVIEW-scoped gate table was extracted out of
  `src/cw/dispatch/routing.py` into a new `src/cw/dispatch/review_gates.py`
  module as part of adding the probe, shrinking `routing.py` toward the
  ~1000-line module ceiling instead of growing it further.

- **Claude-native review adjudication seam with `cw review adjudicate`/`verify-fixes` subcommands (#1805):**
  review findings can now carry an `accepted`/`rejected`/`deferred`/`dropped`
  disposition and be adjudicated without shelling out to the codex CLI — `cw
  review adjudicate` records FIX/REJECT/DEFER decisions per finding, `cw
  review verify-fixes` re-checks `fixed` dispositions against the fix-cycle
  diff and downgrades unsubstantiated claims to `dropped`, and
  `.cw/deferred-findings.md` no longer renders adjudication entries that
  don't match a real finding (and no longer double-counts them in the
  deferred-count filter).

- **`finalize_regress_repeat` companion signal for FINALIZE self-heal
  round-trips with no new commit (#1717):** a FINALIZE self-heal regress
  (#770) that reverts a ticket to `Stage.IMPL` but produces no new commit
  lands back at REVIEW with an unchanged branch head, re-parking the ticket
  with an identical disposition and burning an attempt each cycle with no
  operator-visible signal that this is a *repeat*, not a fresh park (the
  #1644/#1702/#1710 incidents). `src/cw/dispatch/regress_repeat.py` now
  fires `"finalize_regress_repeat"` alongside the ordinary park whenever a
  pass genuinely re-parks the task with the branch head unchanged since the
  regress, and the monitor surfaces it. Also fixes a latent bug in the
  multi-hop stage-walk path where `_advance_task_pointer` cleared
  `task.stage_base_ref` before the walk's REVIEW-rung repeat check could
  read it, meaning the walk-path route could never have detected a genuine
  repeat despite looking identically wired to the directly-tested routing
  functions; the REVIEW-stage guard is also deduplicated so it fires once
  per pass instead of once per call site.

- **`cw doctor` preflight check for missing reviewer agent specs (#1776):**
  new `agent-spec-drift` check runs per configured client, resolving every
  reviewer role in `_REVIEWER_ROLE_AGENT_FILES` the same way #1773's review
  pipeline does (repo-local `.claude/agents/<role>.md` first, then
  `~/.claude/agents/<role>.md` when the repo's `agent_spec_global_fallback`
  gate allows it) and warning when a role has no usable spec — distinguishing
  a blank tracked file from a missing one. Detection only, advisory
  (`ok=True`/`warn=True`, never a hard failure) — surfaces drift before a
  reviewer silently runs unspecified mid-review.

- **OpenCode executor tests, safety, and observability (#1671):**
  `queue_peek` now detects opencode sessions and parses the `.cw/opencode.log`
  JSONL log (backend-aware transcript reader) instead of searching for a
  claude-jsonl transcript — the one rendering surface that is not cleanly
  backend-neutral. New `test_reconcile_opencode.py` covers the live-process
  / dead-process / recycled-PID / cancellation-retains-liveness harvest
  scenarios (no process-tree kill tests — scope removed per #1669 R2).
  Result-door collision tests cover opencode's two write sources
  (EXECUTOR_DIRECT + GIT_SYNTHESIS) racing each other and external writers.
  Lane serialization tests pin `max_parallel=1` for opencode-configured lanes.
  A live smoke test (`test_opencode_contract_live.py`, gated behind
  `INTEGRATION_OPENCODE_LIVE`) and nightly workflow (`nightly-opencode.yml`)
  pin the JSONL event shape against a real `opencode` CLI. Part of #1668.

- **Per-arrival regress marker for the impl-guard staleness gate (#1794):**
  `TicketTask.regressed_into_stage` records a fresh, per-arrival marker
  whenever an operator sends a ticket back to Stage 2 with `requeue
  --regress --stage impl`, so the Pre-Stage Detector Guard in
  `auto-dev-impl.md` no longer short-circuits on HEAD's stale
  impl-complete trailer and silently no-ops the send-back. The new
  `check_impl_guard_staleness.py` deterministic gate script decides
  whether the guard should honor newer tracker comments or an operator
  regress, and a regress-marker verdict is now decoupled from a
  comments-file load failure so a fetch error can no longer mask a real
  regress.

- **Producer-side evidence/line-range window reconciliation (#1792):**
  `_reconcile_evidence_window` repairs a codex-review finding's declared
  line window when it is a few lines short/long of its own evidence's true
  span — first via the exact pre-#1792 gap-tolerant join (byte-for-byte
  compatible with existing #1236/#1715/#1738 behavior), then, only on
  failure, by widening the window within `_LINE_ANCHOR_TOLERANCE` lines and
  requiring an exact (not substring) match so widening can never absorb an
  unrelated adjacent line. Applied both to evidence-quote matching (wide
  `file_window_text` substrate) and to persisted-anchor repair (narrow
  `file_line_text` substrate), reducing false `evidence_not_in_diff`
  rejections without weakening the #1714 false-accept guard.

## [1.32.0] - 2026-08-10

### Added

- **Post-impl scope-conformance gate script (#1779):**
  `.claude/scripts/check_plan_scope_conformance.py` compares the delivered
  diff's file set against the approved plan's `## Files Modified` list and,
  on exceeding a proportionality threshold, emits `status: "blocked"` with
  `blocker.reason: "plan_scope_drift"` and the offending paths enumerated.
  Thresholds are read from a `[tool.cw.scope_conformance]` table in the
  repo's own `pyproject.toml`, fail-safe to module defaults. Deliberately
  ships without any operator-authorized-additions mechanism — see #1786.
  **Known limitation:** the file-list parser recognizes only bullet lists
  under one exact heading, so it is inert on table-formatted plans and fails
  open. Until #1796 lands, a passing result means "no file list could be
  parsed," not "the diff matched the plan."
- **Plan-draft checkpointing during Stage-1 plan generation (#1778):**
  the plan draft is now persisted at checkpoints rather than only on exit,
  so a crashed plan stage no longer loses the entire draft. #1649 persisted
  on exit, and a crash is not an exit.

### Fixed

- **Degraded-reviewer reason no longer dropped before persistence (#1775):**
  `ReviewerFindingsDocument.detail` is now copied onto `ReviewerRunRecord`,
  and the verdict comment renders a `DEGRADED COVERAGE` note naming each
  degraded role, instead of silently persisting an empty reason when a
  reviewer's findings were downgraded.

### Documentation

- **`[tool.cw.codex_review].agent_spec_global_fallback` is now documented
  (#1782):** the key that gates #1773's global agent-spec fallback was
  undiscoverable for the adoption case it exists to serve. Adds a
  `CONFIG_REFERENCE.md` drift-guard test so the documentation cannot silently
  fall out of sync with the code again.

## [1.31.0] - 2026-08-09

### Added

- **`clients.yaml` gains a per-client `quality_gate_commands` field (#1703):**
  the impl/debt worker prompts previously hardcoded `ruff check, mypy, pytest`
  for every client, which was wrong for non-Python clients. When set, the
  configured commands are threaded into `start_session`'s generated prompt in
  place of the hardcoded sentence; clients that don't set it keep the
  existing default wording.
- **`cw event tail` gains `--collapse-repeats` to merge consecutive same-type
  repeats into a summary line (#1754):** consecutive events sharing the same
  type and compact payload collapse into a single `TYPE xN over Mm` line; a
  run broken by an unrelated event re-opens instead of merging across the
  gap. Rejected together with `--follow` (collapsing requires buffering a run
  until it closes, which conflicts with the immediate-flush follow
  contract). Composes with `--dedup-terminal` and `--limit`, applied last in
  the pipeline. `--json` is unaffected — passing `--collapse-repeats` with
  `--json` is a no-op, one JSON line per original event.
- **Reviewer agent specs now fall back to the operator's global copy when the
  repo's own is missing or blank (#1773):** `.claude/agents/<role>.md` is still
  read repo-first, but a worktree that carries no usable copy falls through to
  `~/.claude/agents/<role>.md` instead of silently running the reviewer with an
  empty `## Agent Specification` section. Gateable per-repo via
  `[tool.cw.codex_review].agent_spec_global_fallback` in `pyproject.toml`
  (default enabled). Every outcome — repo, global, or none — is recorded as an
  `AgentSpecStatus` on the review verdict and rendered into the posted review
  comment, so a silently-empty spec is now visible instead of swallowed.

### Fixed

- **`cw lane rm`/`ls`/`add`/`pause`/`resume` now accept `-c`/`--client` (#1607):**
  every other client-scoped subcommand accepts `-c`/`--client` as an
  alternative to a positional `CLIENT`, but the `lane` subcommands only
  accepted `CLIENT` positionally, contradicting the documented `README.md`
  usage. `lane ls` now takes `CLIENT` positionally (optional) or via
  `-c`/`--client` (exactly one required); `add`/`rm`/`pause`/`resume` keep
  the legacy `CLIENT NAME` two-positional form and additionally accept
  `NAME -c CLIENT`.

## [1.30.0] - 2026-08-09

### Added

- **`cw event tail` gains `--limit`/`-n` to bound output to the most recent N
  matching events (#1694):** the flag composes with the existing `--type`/
  `--client`/`--lane`/`--since` filters (filter-then-limit) and is rejected
  together with `--follow`, which streams unboundedly. The default
  (non-`--json`) output format also changed to compact: nested dict/
  list-of-dict payload fields — e.g. `dispatch.tick`'s `lanes` and
  `lane_occupants` — are now omitted, keeping only scalar fields and
  scalar-lists (no length limit — the filter is shape-based, not size-based).
  `--json` output is untouched and remains full-fidelity.

### Fixed

- **`read_events(limit=...)` returned the OLDEST N matching events instead of
  the most recent N (#1694):** the function already accepted a `limit`
  parameter but head-sliced (`events[:limit]`) a list that's in ascending
  chronological order, so `limit=N` silently returned the N *earliest*
  events. No production caller passed `limit=` yet, so this was latent —
  surfaced while wiring up `cw event tail --limit`. Fixed to tail-slice
  (`events[-limit:]`), with `limit=0` special-cased to `[]` (`list[-0:]` is
  a Python trap that returns the whole list, not an empty one).
- **A structural finding anchored on an enclosing def/class is no longer
  dropped as unverifiable (#1743):** `_line_reference_valid`'s existing
  tolerance check only accepts a finding whose cited line sits within a
  small distance of a changed diff line — but a structural finding (e.g. a
  missing type hint, a naming issue) is legitimately anchored on the
  enclosing `def`/`class` line, which is itself rarely a changed line and so
  was silently rejected. When a `worktree` is supplied, validation now falls
  back to `_anchor_in_enclosing_def`, which parses the file's AST and accepts
  the finding if its cited line falls anywhere inside the enclosing
  def/class span (innermost span wins for nested defs). A missing/unreadable
  file or a line with no enclosing definition still returns `False`, so the
  fallback only rescues genuinely structural findings.

- **A converged fix loop is distinguished from a no-op one (#1723):** the loop
  reported convergence whenever no MUST_FIX findings survived, without regard
  for whether any fix cycle had actually changed a file. A run in which every
  cycle's codex fix invocation was a tolerated no-op was therefore
  indistinguishable from one that genuinely resolved the cycle-0 blockers — the
  two render identically while meaning opposite things. `Review` gains
  `had_real_commit`, OR'd across cycles, and the verdict headline now reads
  **UNVERIFIED** for a loop that converged without committing anything rather
  than claiming the findings were resolved. The field defaults to `None` so
  payloads from producers predating it stay explicitly unknown instead of being
  coerced into a false negative; finalized fix-loop results always populate a
  concrete bool.

- **Codex reviewers are grounded in the repo's actual ruff opt-outs and
  complexity thresholds (#1744):** reviewers were raising MUST_FIX findings
  against ruff rules the repo has explicitly ignored, and misreading
  `PLR0915` (too-many-statements) as a line-count metric rather than the
  statement-count metric it actually gates — the exact #1729 failure mode.
  The review prompt now injects a lint-grounding block built from the repo's
  `[tool.ruff.lint]` ignores and pylint-threshold overrides, instructing
  reviewers to downgrade or drop findings based solely on an opted-out rule
  or a misread default, while still treating a concrete security or
  correctness failure as MUST_FIX even when a related rule is ignored.

### Fixed

- **`test_worktree_path_finds_transcript_via_csid` and 5 sibling tests wrote
  into the real `~/.claude/projects/` (#1736):** `claude_project_dir()`
  resolves via `Path.home()` directly, bypassing the `patched_peek` fixture's
  redirection of `CLAUDE_PROJECTS`/`CW_STATE`. `patched_peek` now also
  redirects `HOME`; a new session-scoped `conftest.py` guard fails on any
  leaked `tmp-pytest`/`pytest-of`-named directory under the real path and
  warns (without failing) on any other unexpected new entry, so unrelated
  concurrent Claude Code usage can't flake the suite.

- **A codex review no longer freezes the shared dispatch tick (#1727):**
  `CodexExecutor.spawn()` ran the whole review — per-role `codex exec`
  subprocesses plus the bounded fix loop, up to the full REVIEW budget —
  inside `dispatch_tick`'s own call stack, so one client's review stalled
  spawns for every other client and lane. Pre-flight (session creation and
  the REVIEW-stage/binary-presence checks) still runs on the caller's thread,
  but once it passes the review is handed to a `cw.codex_background` daemon
  thread and `spawn()` returns the session id immediately. The session's
  `session_id` is stamped onto the still-RUNNING dev-queue row *before* the
  handoff, so a crash in the window before dispatch's own post-spawn stamp
  cannot leave a live codex session with no row attributing it. Backgrounding
  costs the two recovery paths a synchronous caller, so both are replaced:
  `run_dispatch_loop`'s shutdown path bounded-joins outstanding review threads
  against one shared deadline and reports the still-running count on
  `DISPATCH_LOOP_EXITED`, and a boot pass parks any codex session left ACTIVE
  by a crash or SIGKILL, which no join can reach. The boot pass keys its
  dev-queue lookup on `(ticket_id, client)`, matching
  `_park_running_task_blocked_on_user`: ticket numbering is per-client, so a
  ticket 21 in two clients would otherwise collide. It additionally requires
  the matched row's recorded `session_id` to *be* the orphaned session, so a
  zombie ACTIVE record from an earlier crashed boot cannot park the healthy
  review that has since claimed the same ticket.

- **Gate parks that do populate breadcrumbs are no longer filtered out of the
  attention stream (#1729):** `BREADCRUMB_ELIGIBLE_PAUSED_STATUSES` omitted
  `codex_must_fix_mechanically_rejected`, the park disposition #1714 introduced.
  That park is the one gate-class park whose breadcrumbs are genuinely populated
  from `blocker.reason` rather than a hardcoded `""` literal, so excluding it
  meant an operator-review park emitted an empty breadcrumb — the single case
  where the operator most needs to know *why* the branch stopped. The constant
  now includes it, and the surrounding comment records the property that makes
  the rest of the exclusions correct rather than accidental: membership here
  does not by itself cause a breadcrumb to be emitted, since the producing
  `_park_*` helper must independently stamp non-empty content at its own call
  site. Every other gate-class park hardcodes `breadcrumbs=""`, so adding it
  here would be cosmetic. The composition test is pinned against the imported
  constants instead of hand-written string literals, closing the transcription
  gap that produced this bug.

- **A valid, fully-verbatim evidence quote spanning hunk context lines was
  wrongly rejected as `evidence_not_in_diff` (#1738):** the real #1729
  diagnostics artifact still on disk showed a `SysAdmin Reviewer` SHOULD_FIX
  finding on `tests/test_dispatch.py` claiming lines 9522-9527 rejected, even
  though its 6-line evidence quote is a genuine, byte-exact copy of the
  post-change source at those exact lines — a fourth mechanical rejection
  mode distinct from #1715's near-line-anchor/marker-normalization fixes and
  from the ticket's own (unverifiable, likely fabricated) "no quotable
  evidence span" hypothesis. Two compounding bugs: `_parse_unified_diff`
  only ever recorded content for `+`-prefixed added lines, so the 5 of 6
  claimed lines that were unchanged context had no entry at all in the
  line-content map; and `_resolve_line_window` snapped *every* claimed
  endpoint onto the nearest *added* line even when the endpoint was already
  exactly correct, silently shrinking `(9522, 9527)` down to `(9521, 9526)`
  and discarding the tail of the quote. `CapturedDiff` gains a second map,
  `file_window_text`, alongside (not replacing) `file_line_text` — it also
  captures context-line content at its real new-file line number (a removed
  line still has no new-file position and stays excluded). A new sibling
  resolver pair, `_nearest_hunk_line`/`_resolve_hunk_window`, mirrors the
  existing `_nearest_added_line`/`_resolve_line_window` but draws candidates
  from `file_window_text`; `_evidence_in_claimed_lines`'s windowed branch
  routes through the new pair, while `_line_reference_valid`'s
  anchor-*validity* gate and `_resolved_finding`'s persisted-anchor snap both
  keep calling the original added-line-only functions, unchanged — an
  accepted finding's `line_start`/`line_end` still snap onto the nearest
  genuine added line (`9521`/`9526` for this fixture), not the reviewer's raw
  claimed endpoints, so downstream consumers keep pointing at real changed
  source. In a representative before/after aggregate check combining this
  fixture, its negative control, and the two existing #1715 fixtures, 1 of 4
  findings that was incorrectly rejected pre-fix is now correctly retained
  post-fix (retained/raw: 2/4 → 3/4).

  Mutation-proof seam check (#1628 convention): with the fix applied,
  `test_hunk_context_window_evidence_retained` passes —

  ```
  tests/test_review_findings.py::TestValidateReviewerDocument::test_hunk_context_window_evidence_retained PASSED [100%]
  1 passed in 0.12s
  ```

  Reverting the full production side of this fix — `CapturedDiff.file_window_text`,
  `_nearest_hunk_line`/`_resolve_hunk_window`, `_evidence_in_claimed_lines`'s
  rewiring onto them, and the `_parse_unified_diff` 3-tuple→4-tuple signature
  change and its call sites (test file untouched) — reproduces the original
  rejection —

  ```
  E       ValueError: not enough values to unpack (expected 4, got 3)
  tests/test_review_findings.py::TestValidateReviewerDocument::test_hunk_context_window_evidence_retained FAILED [100%]
  1 failed in 0.22s
  ```

  The failure surfaces at the `_parse_unified_diff` unpack (the test's own
  fixture builder calls it directly and always unpacks 4 values) rather than
  at the evidence-containment assertion the fix is actually about — expected,
  since the signature change is part of the same seam being proven, not a
  separate one.

- **The fix loop only persisted cycle 0's review-verdict snapshot, not the
  cycle that actually produced the park (#1739):** `_persist_cycle0_snapshot`
  generalizes to `_persist_cycle_snapshot`, called once per fix cycle (0
  through the terminal cycle) instead of only before the loop starts. Every
  exit path now threads the latest cycle's pointer, so whichever cycle's
  `ReviewVerdict` actually produced a park (e.g.
  `codex_must_fix_mechanically_rejected` on a later cycle, as in #1729) is
  the one an operator finds referenced in `friction_highlights`, instead of a
  stale cycle-0 snapshot that may not even contain the offending finding.

## [1.29.0] - 2026-08-08

### Fixed

- **A mechanically-rejected MUST_FIX no longer reads as a clean review
  (#1714):** `consolidate_verdict` computed `blocking` from accepted findings
  only, so a MUST_FIX rejected for a mechanical reason (bad line anchor,
  evidence not found in the diff, unknown file) landed in `rejected`, never
  reached `must_fix`, and the codex path fell through to `stage_complete`. The
  posted comment then read "Non-blocking — no MUST_FIX findings", and
  `_render_findings` iterates only `accepted`, so the discarded findings
  appeared nowhere at all. In a 9-pass fleet sample, 4 of 4 MUST_FIX findings
  were rejected this way and the review reported clean. `ReviewVerdict` gains
  `rejected_must_fix` — the MUST_FIX-severity subset of `rejected`, selected
  by severity rather than by rejection reason, so any future
  `RejectedFindingReason` is covered by construction — and the codex path now
  exits `blocked` with its own reason and its own park disposition rather than
  reporting success. Deliberately a *second* signal rather than a widening of
  `blocking`: the fix loop gates on `verdict.blocking`, and a finding whose
  anchor could not be located is precisely what must never be handed to an
  autofix loop. The Claude-native coordinator's instruction to discard
  `.rejected` from adjudication is narrowed to non-MUST_FIX severities, since
  the same `consolidate_verdict` serves both backends.

- **The #1709 capability probe reported every host incapable, and cached it
  (#1732):** the probe deliberately runs in its own scratch dir under
  `state_dir()` rather than the review worktree — so it is never inside a git
  repo, and `codex exec` refuses to start outside one ("Not inside a trusted
  directory and `--skip-git-repo-check` was not specified", exit 1) before any
  sandbox work happens. `_is_probe_error` classified that as neither a timeout
  nor a spawn error, so it fell through to `_classify_capability_failure`,
  matched no known marker, and returned a determinate `unknown` — which was
  then written to a cache that has no TTL. Every codex review would have been
  marked degraded, and #1702 hard-parks the REVIEW stage on degraded health:
  the exact failure #1709 was filed to eliminate, reproduced through a new
  mechanism. The probe now passes `--skip-git-repo-check`, and
  `_is_probe_error` additionally treats "codex exited non-zero having written
  nothing to stdout" as a probe error — degrading this one run, logged, and
  never cached — per R7's requirement that a transient failure must not become
  silently permanent. Keyed on empty stdout rather than on any particular
  message, so a new refusal reason inherits the safe behavior; a genuinely
  incapable sandbox still *replies*, so it is still classified and cached as a
  real verdict. Operators who ran a codex review between #1709 and this fix
  must clear the poisoned cache at
  `~/.local/share/cw/codex-review/capability-cache.json`. Found by running the
  shipped probe end-to-end against merged main while the unit suite was fully
  green — every probe test used a fake runner, so nothing exercised a real
  `codex exec` invocation.

### Added

- **Codex filesystem capability is now probed, not assumed (#1709):** the
  codex-review path used to tell every reviewer "do not rely on filesystem
  access" as a hardcoded constant. That was true of exactly one runtime. The
  discriminator turns out to be the *install method*, not the OS: a
  snap-confined codex gets its own PATH/mount namespace, cannot see the host's
  `bwrap`, and fails closed — while a non-snap install on the same machine
  reads the worktree fine. A host-side `which bwrap` check answers CAPABLE for
  the snap install and is wrong, so `cw` now asks codex itself, via a real
  `codex exec --sandbox read-only` read of a sentinel file whose value never
  appears in the prompt.

  The verdict is cached on disk at
  `~/.local/share/cw/codex-review/capability-cache.json`, keyed by a runtime
  fingerprint (cli version, platform, install type, sandbox mode) and with **no
  TTL** — the fact only changes when the codex install does, so re-probing on a
  timer would spend a model round-trip per dispatch tick to re-learn it. Delete
  the file to force a re-probe. A probe that never *completed* (timeout, spawn
  failure) degrades that one run and is deliberately not cached, so a transient
  failure cannot become silently permanent.

  Reviewers on a capable runtime now get a prompt variant that permits reading
  beyond the inlined diff (consumer search, prior-art search, repo-wide
  regression verification); write access is neither offered nor possible, and
  the schema/degraded/escalation rules are shared verbatim between the two
  variants so capability can never quietly alter the output contract. Failures
  are classified — `sandbox_incapable`, `install_incomplete`, `unknown` — rather
  than collapsed into one boolean, because a broken install and a confined
  sandbox produce the same "cannot read" answer and want opposite remedies. The
  selected mode is recorded on `ReviewVerdict.capability_mode` /
  `capability_reason` and in a per-session `codex-capability.json` diagnostics
  artifact. Rendering it in the verdict comment is deferred to #1725.

- **The probed capability mode now renders in the verdict comment (#1725):**
  closes the loop #1709 opened — `render_verdict_comment` gains
  `_render_capability_note`, which prints a one-line `capable`/`degraded`
  (with reason) annotation when `ReviewVerdict.capability_mode` is set, and
  renders nothing for a verdict that never probed (`capability_mode is
  None`), so an unprobed run is never mistaken for a probed-and-unknown one.

- **OpenCode executor backend foundation (#1669):** `opencode` is now a
  first-class executor backend, selectable via `backend: opencode` in
  `StageExecutorConfig`. Spawn is fire-and-forget (mirroring `LocalExecutor`):
  `opencode run --format json --pure --dir <worktree>` is launched as a
  detached subprocess, PID + start-time are captured on `LocalLivenessHandle`,
  and the session is left ACTIVE until `reconcile/local` harvest detects the
  dead process and parses the JSONL log for the `<<<AUTO_DEV_RESULT>>>`
  sentinel. No `--output-schema` (opencode has none); the sentinel pattern is
  used instead, like the `claude-native` and `local` backends. `--pure` is the
  mechanical permission profile (built-in tools only, never `--auto`).
  Cancellation does NOT kill the process tree — cw stops tracking + parks the
  task; the orchestrator session kills strays. Stage-specific adapters
  (finalize/plan/impl) are follow-on tickets (#1670, #1671). Part of #1668.

- **OpenCode executor finalize adapter (#1670):** `OpencodeExecutor` is now
  FINALIZE-only: `spawn()` returns a typed `BLOCKED`
  (`reason=opencode_<stage>_not_implemented`) for any non-FINALIZE stage,
  mirroring `CodexExecutor`'s REVIEW-only pattern. For FINALIZE, the adapter
  materializes a prompt that instructs opencode to read and follow the
  existing `auto-dev-finalize.md` skill (no new skill file) and emit the
  `<<<AUTO_DEV_RESULT>>>` sentinel with the correct `stage_reached` marker
  (`stage4a_merge_gate`, `stage4b_pr_create`, or `stage5_post_create`). The
  plan-fetch pre-flight is removed for FINALIZE (the finalize flow reads
  `.cw/context.json`, not `.cw/plan.md`). Part of #1668.

- **Per-role codex reviewer metrics, and one-shot reviewer runs are now
  ephemeral (#1710):** reviewer invocations pass `--json` and `--ephemeral`,
  and the JSONL audit stream is consumed into per-role metrics on the existing
  `ReviewerRunRecord` — token usage, tool-call counts, and an
  `unexpected_tool_attempts` list recording any MCP, web, or write attempt made
  during a nominally read-only review. `duration_seconds` is now recorded on
  the success path as well as the failure path, where it was previously
  computed and discarded. `--ephemeral` suppresses Codex's own rollout store,
  which cw never read; cw's own diagnostics are unaffected.

  Two safety properties are deliberate and tested. Telemetry can never
  influence a review's outcome — metrics reach `ReviewerRunRecord` only, never
  `ReviewerFindingsDocument.status`, so a malformed or truncated audit stream
  degrades to "no metrics" rather than to a degraded verdict. This matters
  because #1702 now parks the REVIEW stage on degraded health. And a codex
  build that rejects the new flags is detected and retried once without them,
  so a runtime lacking `--json`/`--ephemeral` records no metrics instead of
  failing every reviewer invocation.

### Fixed

- **Unanchored reviewer findings now reach adjudication instead of being
  silently discarded (#1632):** a finding whose `file` wasn't a key of the
  diff's changed-file set was rejected outright as `unknown_file` before it
  ever reached adjudication, even when the file genuinely exists in the repo
  tree (e.g. a reviewer citing a doc or config file the diff didn't touch).
  `consolidate_verdict`/`validate_reviewer_document` now accept an optional
  `worktree`; when a finding's file resolves to a real path under it, the
  finding is classified `"unanchored"` and routed into `accepted` rather than
  `rejected` — tree-existence proves the path is real, not the evidence
  quote, so an unanchored finding's escalation still goes through the
  ordinary diff-based check. `cw review consolidate` gains `--worktree`
  (defaults to the current directory) and a `--no-tree-evidence` flag to
  disable the relaxation entirely. Omitting `worktree` everywhere keeps
  today's `unknown_file` behavior byte-identical.

- **Degraded review health now actually gates the stage (#1702):** a REVIEW
  result could carry `health.recommendation="EXIT_FOR_HUMAN_REVIEW"` — meaning
  the review itself was incomplete — and still advance to FINALIZE, because
  dispatch routed on `status="stage_complete"` alone and never consulted
  health. In one nine-pass sample 8 of 9 passes derived
  `EXIT_FOR_HUMAN_REVIEW` and all 9 were eligible to advance; whether a lane
  stopped depended on it happening to carry an unrelated signoff rule, so
  safety rested on configuration coincidence. A REVIEW-stage advance now parks
  `BLOCKED_ON_USER` with the distinct `review_health_gate` disposition, which
  is batch-releasable via `dev-queue drain` (re-running review clears it,
  unlike a deliberate force-hold) and escalation-eligible so it pages rather
  than sits. `recommendation="PROCEED"` routing is byte-identical to before,
  and a missing or malformed `health` payload degrades to today's behavior
  rather than to a park. Deliberately scoped to REVIEW: the local/aider IMPL
  path hardcodes `EXIT_FOR_HUMAN_REVIEW` as a pessimistic default (#1580)
  rather than deriving it, so gating IMPL would have permanently stalled
  unattended `IMPL → REVIEW` auto-advance on LOCAL-backend clients.

- **The posted review comment could not distinguish "found nothing" from
  "found and fixed" (#1705):** `render_verdict_comment` only inspected
  `verdict.blocking`/`must_fix`/`accepted`, never `verdict.review` — so a
  fix-loop cycle that converged on a real MUST_FIX finding and a genuinely
  clean first pass both rendered the same "Non-blocking — no MUST_FIX
  findings" string. Root cause was two bugs: `_clean_exit` and
  `_park_scope_violation` (`codex_fix_loop.py`) reconstructed the correct
  cross-cycle `Review` and patched it onto the returned `AutoDevResult`, but
  not onto the returned `ReviewVerdict` — the object `render_verdict_comment`
  actually reads — so the posted comment kept reading the terminal
  re-review's own `fix_cycles_used=0`. Both now stamp the finalized `Review`
  onto the verdict they return, mirroring `_survivors_only_verdict`'s
  existing pattern. Separately, `Review.fix_cycles_used == 0` is produced
  identically by a fix-loop-disabled single pass and a fix-loop-enabled pass
  whose cycle-0 review was already clean — no `Review`-only signal can tell
  these apart, so `render_verdict_comment` (and
  `synthesize_codex_review_result`/`run_review`, which now forward it) takes
  a new required `fix_loop_enabled: bool` parameter to render each history as
  its own state rather than lumping fix-loop-off in with the others. The
  comment also now surfaces a "PARTIAL COVERAGE" note when a reviewer role
  failed to run, reusing `verdict.agents_run` (#1710) — previously that
  signal only reached `Blocker.details` on the zero-documents path, never the
  posted GitHub comment.
- **Reviewer findings with a near-line anchor or a stray diff-marker in
  evidence were wrongly rejected (#1715):** two false-positive rejections on
  top of #1632's diff-anchoring. First, `invalid_line_reference` used exact
  line-number membership, so a finding whose anchor was off by even one line
  from the real added line was rejected even with correct evidence text —
  fleet evidence shows reviewer anchors commonly drift by one to three lines
  (stale line numbers, off-by-one miscounts). Second, `evidence_not_in_diff`
  compared evidence against raw per-file hunk text that still carries
  `+`/`-`/context markers on every line, so a reviewer's genuine multiline
  quote (no markers) couldn't match past the first line, and the windowed
  path had the same exposure in reverse when the reviewer's own quote
  carried diff-style markers (plausible if copied from a rendered diff
  view). Line anchors now resolve via a fixed `±3` line tolerance
  (`_nearest_added_line`: exact match first, else nearest candidate within
  bound), and every evidence-vs-diff substring comparison is routed through
  a marker/whitespace normalization (`_normalize_diff_text`) on both sides.
  The bound is a fixed module constant, not derived from hunk/file size, and
  stays enforced: an anchor farther than 3 lines away, a file not in the
  diff, or evidence that still isn't a genuine substring after normalization
  are all still rejected. In a representative before/after aggregate check,
  2 of 3 findings that were incorrectly rejected pre-fix are now correctly
  retained post-fix (retained/raw: 0/3 → 2/3). An accepted finding's
  `line_start`/`line_end` are also snapped onto the resolved anchor before
  the finding is returned, not left at the reviewer's raw off-by-up-to-3
  claim — otherwise the verdict comment and fix-loop prompt would keep
  pointing at the wrong line even after this fix retains the finding.

## [1.28.0] - 2026-08-07

### Fixed

- **`requeue --stage impl` could bypass to an unrunnable impl session without
  a plan (#1681):** requeuing a task at `plan`/`harden` directly to
  `Stage.IMPL` previously advanced the stage pointer unconditionally, even
  when no `.cw/plan.md` was ever written for the bypassed worktree — the
  common case right after a fresh dispatch tick, since dispatch stamps
  `session_id` but never `worktree_path` on `TicketTask`. The requeue guard
  now checks local-first (via the same read-only primitives
  `create_worktree` uses to decide reuse-vs-rebuild), falling back to the
  tracker's approved-plan comment only when the local read can't prove the
  plan is there, and refuses the bypass with a clear error naming the
  missing plan path when neither source proves sign-off. The `review` and
  `finalize` bypass targets are intentionally left unguarded — both degrade
  gracefully on a missing plan per their own command specs.

- **Earlier-stage terminal sentinel wrongly discarded (#1676):** a headless
  auto-dev session that reports a terminal sentinel from an earlier stage
  than the one it was dispatched at (e.g. a `plan_pending_approval` or
  `review_pending_approval` report surfacing while the task record still
  shows a later stage) is no longer misread by dispatch routing as if the
  work had completed at the later stage. A new `_is_earlier_stage_report`
  predicate now gates Rule 5a's FINALIZE self-heal regress and Rule 1's
  small-tier auto-advance, both of which previously performed an additional
  `task.stage` mutation on the assumption that any sentinel reflected work
  done at the task's current stage — that assumption broke for
  non-advance-claim, earlier-stage reports, silently regressing or
  over-advancing `task.stage`. Both rules now park the task
  `BLOCKED_ON_USER` instead when an earlier-stage report is detected.

- **`cw queue peek` false STOP verdicts from attempt-count churn and stale
  reused-worktree transcripts (#1678):** `_score_session`'s attempts-based STOP
  branch no longer fires on fleet-wide usage-limit outage churn — a high
  attempt counter deliberately does not decrement on a usage-limit death
  (#786), so `parse_transcript` now scans assistant text for the documented
  usage-limit phrasing and `recommend()` downgrades the STOP to a PEEK when
  present. Separately, `format_row` now anchors `age_min`/`idle_min` on
  `Session.started_at` (claim time) instead of a transcript that a reused
  worktree may have inherited from a prior dead session, and nulls
  `idle_min` when it would be logically inconsistent with that anchor.

### Added

- **`HookContextConflictError` carries the conflicting session id, closing
  the phantom-locked-worktree recovery loop (#1674):** a requeue attempt
  that discovers an active session already holds the target worktree now
  records that session's id on the task, and concierge recipe 1 refuses to
  requeue when it cannot spawn into a conflicting context — instead of
  retrying indefinitely and burning the attempt counter. A shared
  terminal-session-status constant also stops an unrelated revert from
  wiping the recorded hook-context-conflict evidence.

## [1.27.0] - 2026-08-07

### Added

- **`cw focus` and `cw statusline render` (#1644):** a session can now say what
  it is working on, and the statusline can show it. `cw focus set
  <client>[/<lane>]` records a pointer keyed by `$CLAUDE_CODE_SESSION_ID` in
  `~/.local/share/cw/focus.json` (own file lock, validated against
  `clients.yaml`, cleared only by `cw focus clear` — no TTL, no pruning), with
  `cw focus show` to read it back. `cw statusline render` turns that into one
  terse segment — `client/lane 2▶ 1⧗ !1`, or `client/lane PAUSED 0▶ 1⧗` for a
  circuit-paused lane — via a three-step ladder: the session's focus, else the
  client whose workspace/worktree tree contains the cwd (aggregated across its
  lanes), else nothing at all. `render` is machine-invoked on every assistant
  message, so it reads only local files (no `gh`, `git`, network, or
  subprocess) and always exits 0: a missing, malformed, or config-drifted
  `focus.json` degrades to the next rung instead of failing. The `!N` count
  reuses `dev-queue status`'s existing `NEEDS_ATTN` predicate — relocated to
  `cw.dev_queue.attention.task_attention_state` so both surfaces share one
  definition — and therefore reflects last-hydrated PR state.

- **Consolidated park — Stage 1 finishes all plan-phase analysis before any
  human-gated exit (#1650):** the plan stage's human gates fired serially
  (ambiguity/premise parks before the plan-quality stations ever ran; the
  large-scope approval exit posted the plan without station findings), so a
  single ticket paid 2–4 operator rounds — one observed ticket bounced
  between `ambiguities_pending_resolution` and `plan_pending_approval` five
  times before being cancelled. When Stage 1 must exit headless with a
  draft in hand it now runs scope classification and both Step 1f stations
  in advisory mode (findings collected only — no markers, no revision
  cycle, a MUST_FIX never converts the park to `blocked`), posts ONE
  `## Pending Verification Scan` comment (parked items, advisory findings,
  `### Approval requested` when Large, and the full draft), and persists
  the draft. Exit statuses and result-payload rules are unchanged; a
  `consolidated park: …` line lands in `friction_highlights`. Step 1a
  explicitly never treats the parked comment's embedded draft as an
  existing plan, and a resumed Large draft still requires approval
  evidence before the approval gate auto-skips.

- **`Verified: DEFER` for runtime-only premises (#1651):** a premise
  checkable only against a live system used to park the run
  (`premises_pending_verification`) even though the human at a desk cannot
  check it statically either — one observed ticket burned six plan
  dispatches re-litigating a single runtime-only premise until the operator
  hand-wrote the "confirm during implementation, halt on mismatch" framing.
  That framing is now a first-class contract: the Product Manager Reviewer
  may tag a premise `DEFER` when it is (a) runtime-only, (b) checkable by a
  cheap bounded probe at implementation start, and (c) safe if false
  (halt-and-report, never silent fallback), carrying mandatory
  `In-implementation check:` / `On mismatch:` fields — either missing
  fails closed to `NO`. Stage 1 partitions premises three ways
  (`self_verified` / `deferred` / `unverified`); `deferred` never parks,
  lands in a `## Deferred Premises` plan section plus a leading
  implementation-phase step that runs the checks before dependent work,
  and leaves one `friction_highlights` audit line per premise. Exit
  gating keys on `parked` + `unverified` only.

- **Stage 1 persists `.cw/plan-draft.md` on every human-gated headless exit
  (#1649):** draft persistence previously fired only on the rare Step 1f.3
  `plan_unreviewable`/`plan_unsound` exits, so the dominant park exits
  (`ambiguities_pending_resolution`, `premises_pending_verification`,
  `plan_pending_approval` — 130 firings in a 3-week window) threw the
  generated plan away and every re-dispatch regenerated from scratch,
  making fresh interpretive choices that surfaced fresh ambiguities and
  cost fresh operator rounds. `auto-dev-plan.md` now defines a single
  draft-persistence rule covering all Stage-1 human-gated headless exits
  with a plan in hand; the existing Step 1a.0 resume check, supersession
  guard, and `no_op`/Step-1g cleanup paths consume it unchanged.
- **`TicketTask.salvage_no_sentinel_at` marks the LOW-path salvage park
  (#1638):** dev-queue schema bumps to v25, adding a durable timestamp field
  stamped by `transition_task_status` when a task transitions to
  `BLOCKED_ON_USER` with disposition `needs_salvage` — the LOW-path salvage
  outcome (`salvage.py`'s single call site, funneled through
  `_notify_needs_salvage`). `task.stage`/`stage_high_water` are deliberately
  left untouched so `unblock_ticket` respawns the row at the stage that
  actually stalled, instead of restarting from scratch. Migration backfills
  the field as the 25th per-task filler.

- **Recurring attention signal for starved circuit-paused lanes (#1630):**
  a lane paused by the circuit breaker while a task still waits in it no
  longer sits silently — `dev-queue status` now surfaces the paused-with-
  pending lane, and dispatch emits a recurring `SESSION_NEEDS_ATTENTION`
  (not just a one-shot) for as long as the lane stays starved, so an
  operator watching the event stream doesn't miss it after the first
  notification scrolls by. Lane resume clears the notify debounce stamp,
  and each firing timestamps its `session_id` so `dedup-terminal` treats
  every recurrence as distinct instead of collapsing them into one.

- **`stalled_retry_cap_parked` payloads carry correction-signal fields
  (#1625):** `ReapCandidate` gains `regress_attempts`/`spawn_error_count`
  fields (mirroring the existing `attempts` field), stamped at the
  stalled-retry-cap park emit site. Both `SESSION_NEEDS_ATTENTION` and
  `SESSION_REAP_PROPOSED` payloads now carry `crashed`/`regress_attempts`/
  `spawn_error_count` when the disposition is a stalled-retry-cap park —
  scoped strictly to that reason via a shared `_apply_correction_signal_fields`
  helper in `cw.reconcile._shared`, so a consumer no longer has to
  cross-reference the two events by hand to see retry/regression state.

- **`_stamp_salvage_stage` forces `stage=FINALIZE` at reconcile's four
  salvage backstops (#1629):** `tasks.py`'s timed-out-merged completion, and
  the merged branches of `idle`/`phantom`/`stalled`'s reconcile mutations
  each stamped a terminal `disposition="shipped"` while leaving `task.stage`
  advertising a stage the ticket never finished. Each now calls the new
  `_stamp_salvage_stage` helper (`cw.dev_queue.lifecycle`, re-exported from
  `cw.dev_queue`) to force `stage` to `FINALIZE`, emitting
  `TASK_STAGE_CHANGED` via the existing `_emit_stage_change` chokepoint.
  `stage_high_water` is deliberately left untouched, so a completed row
  where `stage_high_water != stage` now identifies a salvaged completion.

- **Anchor breadcrumb-eligible paused statuses, the sentinel health-field
  check, and the operator-event doc example against silent drift (#1597):**
  a new `BREADCRUMB_ELIGIBLE_PAUSED_STATUSES` constant in
  `cw.dispatch.routing` (composed from `STAGE_FAILURE_STATUSES` minus
  `scope_exceeded`/`forbidden_area`, which never carry a blocker per the
  #777 exception, plus the `_AWAITING_OPERATOR_REASON` substitute) anchors
  `attention_monitor.sh`'s hand-transcribed `_BLOCKER_REASON_PAUSED_STATUSES`
  set (outside `src/cw`, so it can't import the constant) to a
  `routing.py:131` file:line comment; `cw-validate-result`'s
  `validate_sentinel.py` now derives its `health_present` check from an
  `_EXPECTED_HEALTH_FIELDS` allowlist guarded at import time against
  `cw.auto_dev_result.Health.model_fields` instead of an inline
  string-literal set; and a new drift-guard test asserts
  `CONFIG_REFERENCE.md`'s documented `operator_channel_forward.event_types`
  example matches `_DEFAULT_OPERATOR_EVENT_TYPES` exactly. No behavior
  change in any of the three — doc and code already agreed; only the guards
  are new.

### Changed

- **harden-ticket repositioned as targeted pre-flight (#1655):**
  `/harden-ticket` front-loaded an operator round for every non-trivial
  ticket to compensate for the pipeline surfacing findings one exit class
  at a time — duplicating the sweep the plan stage runs anyway, missing
  plan-drafting-precision findings, and rotting within hours when a
  dependency PR merged. With consolidated park (#1650) and draft
  persistence (#1649) landed, the default flips to dispatch-first: round 1
  of the pipeline IS the hardening sweep, grounded in dispatch-time code
  with the draft attached. The skill keeps four mandatory cases —
  multi-task plan docs with verbatim code blocks (the pipeline cannot
  sweep the plan doc itself), public-contract tickets, tickets already
  bouncing (reactive trigger unchanged), and zero-interrupt batch waves.
  `orchestrate-sprint` Phase 2 gets the same default flip, keeping its
  read-fresh-plan-comments rule.

- **Headless re-dispatch enters via stage detection — implicit `--resume`
  (#1652):** the durable-signal stage detector was informational without an
  explicit `--resume`, so a headless queue re-dispatch always re-entered at
  Stage 1 — observed re-verifying a branch whose implementation had already
  shipped and re-posting an already-open question. Headless invocations now
  always run `detect_current_stage()` first and, when the durable signals
  are unambiguous and internally consistent, enter at the latest detected
  stage exactly as explicit `--resume` does (emitting `resumed_from_stage`).
  Signal conflict or ambiguity (branch without plan markers, commits
  without trailers) falls back to Stage 1; stage-entry gates and per-stage
  detector guards are unchanged; interactive mode without `--resume` keeps
  the detector informational.

- **Multi-marker gate resolves newest-wins instead of hard-EXITing
  (#1654):** when Step 1b's pre-flight-resolutions extraction found more
  than one marker-bearing comment it EXITed `ambiguities_pending_resolution`
  and demanded a manual `/harden-ticket` consolidation — a full operator
  round (~13h mean park latency) spent on a mechanical slip, and a contract
  mismatch with `harden-ticket/SKILL.md`, which already declares the newest
  superseding comment the single source of truth. The pipeline now uses the
  marker-bearing comment with the latest created timestamp, appends a
  `multi-marker` `friction_highlights` warning, and proceeds; body-over-
  comment precedence and the #967 `## Multi-Marker Gate Blocked` tally
  exclusion are unchanged, and harden-ticket's marker-stripping guidance
  relaxes to recommended hygiene.

### Fixed

- **Human-gated parks are no longer mechanically re-dispatched or
  duplicated (#1653):** a ticket parked on a human gate
  (`ambiguities_pending_resolution` / `premises_pending_verification` /
  `plan_pending_approval` / `review_pending_approval`) could be fed back
  into dispatch with zero new information — observed as 10 mechanical
  retries on a fixed ~2h39m cadence (~20.5h) that never left the plan
  stage. Two loopholes closed: `add_ticket` now refuses to insert when a
  `BLOCKED_ON_USER` / `AWAITING_OPERATOR_SIGNOFF` row already owns the
  ticket (previously a silent sibling row was minted, later surfacing as
  `terminal_sibling` reconcile noise; the CLI now points at
  `requeue`/`approve`), and `cw doctor --reap`'s class-5 wedge path
  (dead-session `BLOCKED_ON_USER` collapse — the one revert path with no
  disposition gate) now excludes human-gated dispositions at both the
  detector and the shared `_collapse_blocked_on_user_tasks` chokepoint,
  sourced from `PAUSED_FOR_USER_INPUT_STATUSES` so the sets cannot drift.
  `orchestrate-sprint` codifies the operator rule: a human-gated park is
  retry-eligible only after a tracker-state delta (new comment, body edit,
  or approval reply).

- **`approve` can release a `scope_hint`-gated park (#1640):** the approval
  gate only ever checked `session.last_result.status` against
  `SCOPE_GATED_APPROVAL_STATUSES`, so a ticket parked by the `scope_hint`
  escalation gate (`task.disposition == "approval_gate"`, with no matching
  `last_result` status) could never be released via `approve` — the operator
  had to fall back to `requeue` instead. `approve` now also checks
  `task.disposition`, extracted into a new `_not_at_approval_gate` helper,
  and either release condition is sufficient. The gate's error message now
  reports both `disposition` and `last_result` status so a future mismatch
  is easier to diagnose.

- **`complete_timed_out_merged_tasks` no longer over-trusts a
  spawn-error-only claim history (#1623):** `_is_never_claimed` narrows from
  `attempts == 0 and session_id is None` to `session_id is None and
  attempts == task.spawn_error_count` — this reconcile backstop previously
  matched only the exact #1387 shape, so a task where every attempt died on
  the generic spawn-error path (`attempts == spawn_error_count`, observed
  twice in the wild) could be marked `shipped` by borrowing an unrelated
  session's merged PR despite never having attached to a worker at all. The
  usage-limit-only gap (`attempts > spawn_error_count`, never attached) is a
  known accepted gap tracked in #1631, not closed here.

- **`scope_hint` escalation now binds at all three routing park sites, not
  just one (#1617):** only Rule 1 (`_route_scope_gated_approval`) honored a
  `scope_hint="large"` ticket's REVIEW-boundary park; Rule 3
  (`_route_stage_success`) and the stage-walk's REVIEW rung never consulted
  `task.scope_hint`/`_resolve_scope_tier`, so a worker that skipped the
  `review_pending_approval` sentinel (a Checkpoint 3a auto-continue, or a
  literal `stage_complete`) could sail straight to `FINALIZE` unattended. A
  shared `_should_gate_for_scope_hint` predicate and `_park_scope_hint_gate`
  helper now wire the escalation into both bypass sites, checked ahead of
  the finalize-hold and signoff gates. A new
  `dispatch.scope_routing_decision` audit event (diagnostic trail, not an
  operator alert — excluded from `_DEFAULT_OPERATOR_EVENT_TYPES`) records
  the sentinel tier, `scope_hint`, resolved tier, which rule fired, and the
  resulting disposition at all three `routing.py` park-decision sites plus
  the `approve` gate-release site.

- **BREAKING — `tasks --json` emits the full `TicketTask` field set
  (#1618):** `_task_to_dict` hand-listed 16 of `TicketTask`'s 43 fields,
  silently dropping `scope_hint`, `computed_scope_tier`, `stage`,
  `hold_finalize`, and 23 others from `cw dev-queue tasks --json`. It now
  calls `task.model_dump(mode="json")` directly. `created_at`'s JSON shape
  moves from a `+00:00` UTC offset suffix to a `Z` suffix under this dump
  mode; `status` and `worktree_path` shapes are unchanged. No in-repo
  consumer parses the suffix (`tests/test_dev_queue.py`,
  `.claude/skills/cw-fanout`, `src/cw/data/GUIDE.md`, and `CHANGELOG.md`
  itself all checked clean) — the population actually at risk is an
  external `jq`/script consumer of `cw dev-queue tasks --json`. The human
  table also gains `SCOPE_HINT`/`COMPUTED_SCOPE_TIER`/`STAGE` columns.

- **`review_recipes/_shared.py`'s four attention-state constants are now
  type-annotated (#1613):** `_ATTENTION_CHANGES_REQUESTED`,
  `_ATTENTION_CI_FAILING`, `_ATTENTION_NO_REVIEWER`, and
  `_ATTENTION_MERGE_BLOCKED` were bare, unannotated `str` values with no
  type link to `cw.pr_hydrate.PrAttentionState`, the canonical `Literal` for
  this vocabulary — a typo in any of them would type-check cleanly and
  surface only as a silently-never-matching runtime comparison. Each is now
  annotated `PrAttentionState` so mypy catches drift; a comment notes why
  only four of the `Literal`'s five members have a recipe here
  (`ready_to_approve` has nothing to auto-fix).

- **Salvaged sessions no longer mark failed tickets as done (#1566):**
  reconcile's salvage path and live dispatch classified the same terminal
  `AutoDevResult` status oppositely — dispatch held `scope_exceeded`,
  `forbidden_area`, `merge_gate_blocked`, and `merge_pending` at
  `BLOCKED_ON_USER`, while salvage routed all four to `COMPLETED`, so a ticket
  whose worker had actually stopped short was silently closed out. Both paths
  now read a single classifier, `queue_status_for_terminal_sentinel` (with its
  `SALVAGE_HOLD_STATUSES` set) in `cw.auto_dev_result.schema`, and a drift-guard
  test pins dispatch's own status sets against it.

### Changed

- **Plan signoff markers have one canonical home (#1567):** `_marker_version`
  moved from `cw.reconcile.gate_recipes` to `cw.dev_queue.lifecycle`, joined
  there by a new `_plan_body_signoff_ok` that composes it over both signoff
  markers. `_plan_is_reviewed` now delegates to that shared predicate instead of
  a bare `marker in body` substring check, so an unclosed marker comment is no
  longer accepted as a reviewed plan. `gate_recipes` imports the marker helpers
  and constants from `cw.dev_queue` rather than keeping its own copies.

## [1.26.0] - 2026-08-02

### Added

- **Cycle-0 MUST_FIX findings are persisted for every codex fix-loop exit
  (#1485):** a fix loop that converged cleanly previously reported
  "Non-blocking — no MUST_FIX findings," discarding the content of the
  findings it had just fixed and leaving no record that anything was wrong.
  The cycle-0 `ReviewVerdict` is now captured once before the loop begins and
  written via `write_review_verdict` into
  `diagnostics_bundle_dir(<session_id>)/cycle0-findings.json`, so the snapshot
  survives every exit path — clean convergence, cap or budget exhaustion,
  scope violation, fix-invocation failure, and an unparseable mid-loop
  re-review. A pointer to the file is appended to the sentinel's
  `friction_highlights` on each of those paths, since a clean exit carries no
  `Blocker` for the usual diagnostics pointer to attach to and the artifact
  would otherwise be undiscoverable without knowing the session id. Retention
  follows the existing `diagnostics_retention_hours` sweep (default 24h); a
  write failure logs a WARNING and never interrupts the loop. This is the
  auditable record named as a precondition for re-enabling
  `codex_fix_loop_enabled` on a supervised lane.

### Fixed

- **Self-reported `scope.files` / `scope.lines_actual` are now verified against
  real git facts (#1487):** a worker computing its diff against a stale
  merge-base could report 18 files / 1567 lines for a branch that actually
  changed 3 files / 152 lines (#1393), and nothing downstream noticed. A new
  `cw.worktree.compute_branch_diff_scope` resolves the merge-base against
  `origin/<default_branch>` fresh and measures the branch's own diff;
  `reconcile_result_scope` compares that measurement against the self-report and
  overwrites both fields when they disagree, logging a WARNING on a gross
  divergence (zero-vs-non-zero either way, or a ratio past 2x). It is wired into
  all three producer families: reconcile-sweep salvage
  (`_parse_any_sentinel_from_transcript`, covering all eight call sites across
  idle / phantom / stalled / concierge), the headless Stop-hook parse
  (`_parse_headless_sentinel`), and codex-review synthesis — where
  `synthesize_codex_review_result`'s hardcoded `files=0, lines_actual=0`
  placeholder is replaced by a real measurement. Every path fails open: a
  pre-impl exit, a missing worktree, or an unverifiable git state leaves the
  result untouched and never raises. `local_runner._git_facts` now shares the
  same numstat parser, so the two scope producers cannot drift.

## [1.25.0] - 2026-08-02

### Added

- **`operator_github_login_by_repo` config field (#1171):** a repo-keyed
  operator-login override on `OrchestratorConfig`, consulted at the
  client-less entry points that have no `ClientConfig` to read the existing
  `operator_github_login` override from — `cw review register`, the
  `review_requested` webhook handler, and `hydrate_pr_states`. The new
  `resolve_operator_login_for_repo` resolver never calls `cached_gh_login()`
  itself (per-repo resolution runs many times per hydrate tick; an inline
  call would reintroduce the #1195 subprocess retry storm) — callers thread
  a caller-resolved fallback through instead.
- **`review_requested` events now relay through `pr-events.yml` (#1169):**
  the workflow adds `review_requested` to its `pull_request` trigger types
  and builds a payload from `requested_reviewer`/`requested_team` +
  `sender.login`, closing the producer side of RFC 0011 S2 (the server-side
  consumer, `_handle_review_requested_sync`, already existed). The
  `pull_request` case now dispatches on `github.event.action` before the
  merged-gate, since a `review_requested` delivery always has `merged=false`
  and would otherwise be silently swallowed as "PR closed without merge."
- **`cw dev-queue drain --held` (RFC 0011 A4, #1161):** batch-requeues every
  operator-availability-park (`disposition=awaiting_operator`)
  `BLOCKED_ON_USER` ticket for a client back to its own current stage in one
  command, continuing past a per-ticket failure instead of aborting the
  batch (`--client` required, `--lane`/`--dry-run` optional). Emits
  `TICKET_REQUEUED` per drained ticket and exits nonzero iff any selected
  ticket failed to drain. A3 force-holds (finalize-gate holds, #1160) are
  explicitly excluded — only Rule-5 availability parks are batch-drainable.
- **Proactive finalize hold — `hold_finalize` field, `finalize_gate` config,
  `gate.auto_approve_held` event (RFC 0011 A3, #1160):** schema v23 adds
  `TicketTask.hold_finalize` (`Literal["manual"] | None`) plus
  `LaneConfig.finalize_gate` / `OrchestratorConfig.default_finalize_gate`,
  letting an operator force a ticket to park at
  `BLOCKED_ON_USER`/`finalize_gate_held` ahead of an otherwise-unattended
  ship instead of finalizing automatically. Set per-ticket via
  `cw dev-queue add --hold-finalize`; released only by an
  operator-initiated `cw dev-queue approve` (any automatic caller that
  hits an armed hold now emits `GATE_AUTO_APPROVE_HELD` as a correction
  instead of silently shipping). Not batch-drainable via `dev-queue drain
  --held` (see above).
- **Attention-digest coalescing (RFC 0011 A6, #1162):** schema v24 adds
  `TicketTask.attention_digest_buffered_at`; three new `OrchestratorConfig`
  fields — `attention_digest_window_tz` (default `America/New_York`),
  `attention_digest_window_start_hour`/`_end_hour` (default `8`/`20`), and
  `attention_digest_idle_floor_seconds` (default `60`) — govern when a held
  (`HOLD_DISPOSITIONS`) `session.needs_attention` park gets buffered into a
  single digest push instead of forwarded immediately. The digest flushes
  once the local-timezone delivery window is open AND the idle-drain floor
  has elapsed since the most recent buffered arrival; every non-held event
  (genuine blocked/broken parks, ticketless fleet-wide events) still
  forwards unbatched, exactly as before. **Operator-visible by default:**
  a held attention park that arrives outside 8am–8pm America/New_York no
  longer pushes immediately — it waits for the window to open.
- **`ssh-key-loaded` diagnostic in `cw doctor` (#1400):** surfaces whether
  an ED25519/RSA key is loaded in the ssh-agent — the same condition the
  dev-queue dispatch SSH-key preflight gate (#927) already blocks on, now
  visible as a non-blocking warn-only check in `cw doctor` output too.
- **Advisory CHANGELOG check on pull requests (#1532):** a new
  `changelog-advisory.yml` workflow emits a non-blocking `::warning::`
  annotation when a PR touches `src/cw/**` without touching `CHANGELOG.md`.
  Advisory only — it never fails the job, since docs-only, test-only, and
  default-off "dark release" plumbing PRs legitimately have nothing to
  document. Evaluated per-PR rather than accumulated since the last tag, so
  a single existing `[Unreleased]` entry cannot mask any number of PRs that
  added none. The file list is read via `gh api ... --paginate`, not
  `gh pr view --json files`, which silently caps at 100 entries.
- **`dispatch-guard.yml` watches the real dispatch/reconcile paths for the
  first time (#1565):** the workflow's push-path filter and in-job
  `git diff` both targeted `src/cw/dispatch.py` and `src/cw/reconcile.py` —
  flat modules that have never existed in this repo's history; both were
  born as packages. The unreleased-changes safety net has therefore been
  inert since the workflow was authored. Repointed at `src/cw/dispatch/**`
  and `src/cw/reconcile/`; confirmed live by issue #1583, opened
  automatically the same day once real dispatch/reconcile changes landed
  post-release.

### Changed

- **BREAKING — `codex_fix_loop_enabled` moves from `ClientConfig` to
  lane/global scope (#1553):** `ClientConfig.codex_fix_loop_enabled` is
  removed outright. `ClientConfig` is `extra="forbid"`, so any
  `~/.config/cw/clients.yaml` that still sets `codex_fix_loop_enabled` on a
  client block — `true` or `false` — now fails config validation and
  breaks every `cw` command until fixed. Replaced by the new
  `LaneConfig.codex_fix_loop_enabled` (`Literal[True] | None` — a lane can
  only opt IN, never opt a `True` global default back out) with
  `OrchestratorConfig.default_codex_fix_loop_enabled` (default `false`) as
  the global fallback. **Migration:** delete the client-level
  `codex_fix_loop_enabled` line. If it was `false`, deleting it is a no-op
  (matches the new default) and no replacement is needed. If it was `true`,
  add `codex_fix_loop_enabled: true` to the relevant lane block instead (or
  set `default_codex_fix_loop_enabled: true` in `orchestrator.yaml` to
  restore it fleet-wide).
- **`TicketTask.disposition` distinguishes hold-class parks from other
  terminal parks (RFC 0011 A1, #1254):** a park caused by operator/
  dependency unavailability now stamps the shared `awaiting_operator`
  disposition (visible in `cw dev-queue list` / JSON output) instead of the
  verbatim status it previously carried, via the new
  `_hold_aware_disposition` helper and `HOLD_DISPOSITIONS` namespace
  threaded through both the dispatch staged-decision table and all six
  reconcile salvage/foreign-result call sites. Building block for the new
  `dev-queue drain --held` command (above); `_derive_disposition` itself is
  unchanged for every other case.
- **`install-skills.sh` symlinks commands and skill dirs instead of copying
  them (#1535):** `~/.claude/commands/<name>` and `~/.claude/skills/<name>`
  now point directly into the checkout's `.claude/` tree — one copy on
  disk, so drift between the tracked repo and the global install is
  structurally impossible (the exact class of bug `skills-commands-drift`
  in `cw doctor`, added in 1.24.0, exists to catch). The installer
  self-migrates a prior copy-based install and repoints a stale symlink on
  the next run; the excluded-commands list also moves from a hardcoded
  array to `scripts/excluded-commands.txt`, shared with `cw doctor`'s drift
  check.
- **Release gate strictness matched to CI (#1565):** `release.yml` and
  `scripts/release.sh` ran `mypy src/` while CI and CLAUDE.md gate 4 require
  `mypy --strict src/` — a weaker duplicate of the quality-gate list that
  could let a `--strict`-failing change through a release build.
  `release.sh` also gained the missing `ruff format --check` step. Both
  release surfaces' version-mismatch guidance was corrected: it told the
  operator to edit a version literal in `src/cw/__init__.py` that no longer
  exists (`cw.__version__` resolves dynamically from installed distribution
  metadata) — now points at `pyproject.toml` + `uv sync`, matching
  `docs/release-playbook.md`'s corrected release-mechanics section.
- **`cw-fanout`/`cw-followup` monitoring scripts stop re-deriving cw-owned
  paths (#1565):** `wave_status.py` hardcoded
  `~/.local/share/cw/dev_queue.json` without `cw.config.STATE_DIR`'s
  `XDG_DATA_HOME` branch — an operator with `XDG_DATA_HOME` set silently got
  an empty wave status, since `_load_tasks` treats the missing hardcoded
  path as "no tasks." The script stays import-free by design and now
  mirrors the 3-line XDG branch. `parse_sentinel.py` inlined the transcript
  project-dir path encoding (`replace('/','-').replace('.','-')`) instead of
  calling `cw._util.claude_project_dir` — the exact single-replace encoding
  bug #463 fixed there once would not have propagated to this copy; it now
  imports and calls the canonical helper.
- **`_KNOWN_STATUSES`, `SUPPORTED_SCHEMA_VERSIONS`, and `DRAIN_DISPOSITIONS`
  now derive from their schema home instead of re-enumerating it (#1565):**
  three hand-typed vocabularies that could silently drift from
  `schema.py`'s `Status`/`SchemaVersion` Literals. `parse.py`'s
  `_KNOWN_STATUSES` is now `frozenset(get_args(Status))` — a divergence
  previously could have short-circuited a schema-valid status into
  `BlockedResult` before Pydantic ever saw it. `SUPPORTED_SCHEMA_VERSIONS`
  is now derived from a new single-source `schema.SchemaVersion` Literal.
  `drain.py`'s `DRAIN_DISPOSITIONS` is now
  `HOLD_DISPOSITIONS - {FINALIZE_GATE_HELD_DISPOSITION}` instead of a
  hand-pinned set whose own comment admitted the excluded constant "does
  not exist on main yet" — stale within a day of being written, since
  #1160 had already landed. No behavior change: all derived values are
  byte-identical to what they replace.
- **Dead `_assistant_text_from_transcript` removed from `cw.reconcile`
  (#1565):** zero call sites in `src/` or `tests/`, superseded by
  `_iter_assistant_records`, which reimplements the same per-record content
  guard with timestamps. Removed the function and its stale re-export from
  `cw.reconcile.__init__`'s `__all__`.

### Fixed

- **Codex review prompts no longer send dangling doc references (#1548):**
  6 of the 9 large-tier reviewer specs told codex to consult
  `output-formats.md`, `review-tone-guide.md`, or `testing-philosophy.md` —
  files codex has no filesystem access to read. The severity taxonomy,
  tone guide, and (for Test Reviewer) the 13-item testing checklist are now
  inlined directly into the prompt instead, ahead of `_OUTPUT_INSTRUCTIONS`.
- **Codex reviewer tool preconditions no longer suppress diff-groundable
  findings (#1543):** the inlined Agent Specification section was authored
  for a tool-using Claude subagent; codex was silently dropping any finding
  whose spec-defined verification step it had no tool access to perform.
  `_OUTPUT_INSTRUCTIONS` now overrides those preconditions explicitly — an
  unperformed verification step gets reported as a `LOW`-confidence finding
  (naming the unperformed check in `consequence`) instead of being
  suppressed.
- **Reviewer documents must justify a clean `status="ok"` verdict (#1544):**
  `{"status": "ok", "detail": "", "findings": []}` — indistinguishable from
  a reviewer that never actually looked — is now rejected. A clean pass
  with no findings must state what was checked in `detail`;
  `status="degraded"` is the correct signal when a rubric-mandated check
  could not actually be performed. Applies to both the native Claude
  subagent and codex review paths.
- **Review verdict comments surface finding confidence (#1555):** a
  non-`HIGH`-confidence finding now renders an inline `_(LOW confidence)_`-
  style annotation on its line in the rendered PR verdict comment.
  Display-only — confidence still never affects dedup, blocking, or
  partition logic.
- **Codex review health is no longer hardcoded to HIGH/PROCEED on a clean
  pass (#1551):** `synthesize_codex_review_result`'s clean-review branch
  previously reported `Health(HIGH, False, PROCEED)` regardless of what the
  reviewer documents actually said. It now derives health from document
  status — any `degraded` or self-reported `failed` document (no MUST_FIX
  finding, no run failure, but reduced coverage) downgrades health to
  `MEDIUM`/`EXIT_FOR_HUMAN_REVIEW` instead of reporting a spuriously clean
  signal.
- **Local-runner health is no longer hardcoded to HIGH/PROCEED on a clean
  git result (#1580):** `synthesize_git_result`'s clean `stage_complete`
  path claimed `Health(HIGH, False, PROCEED)` on nothing more than "commits
  exist" — no review, no test run, no vetting of any kind. Now reports the
  honest pessimistic default (`MEDIUM`/`True`/`EXIT_FOR_HUMAN_REVIEW`),
  mirroring the fixed-review path's posture. Sibling of #1551 above.
- **`signoff_gate` parks now emit `session.needs_attention` immediately
  (#1552):** all four signoff-gate park sites (three in
  `dispatch.routing`'s staged-decision table, one in `dev_queue.approval`'s
  `approve` CLI path) previously transitioned a task to
  `AWAITING_OPERATOR_SIGNOFF` with no attention push, so an operator only
  learned about the park up to 45 minutes later via the escalation sweep.
  Each now emits `SESSION_NEEDS_ATTENTION` (`paused_status=signoff_gate`)
  before the transition.
- **`cw dev-queue wait` no longer misreports `stage_complete`/
  `merge_pending` sentinels as FAILED (#1565):** `_WAIT_STATUS_EXIT` was a
  hand-typed re-enumeration of `schema.Status` that had drifted — a
  `stage_complete` sentinel (a successful intermediate stage hand-off) fell
  through to the FAILED default instead of being treated as non-terminal,
  and `merge_pending` misreported FAILED instead of the `BLOCKED_ON_USER`
  exit code dispatch already used for the same sentinel. A drift-guard test
  now pins every `Status` value to an explicit mapping or an
  intermediate-advance classification so a future addition fails loudly
  instead of silently exiting FAILED.
- **Release PRs no longer get titled after a `docs(...)` fixup commit
  (#1531):** `/ship-it`'s title ladder skipped `chore` outright, so on a
  release branch the sibling `docs(release): ...` commit won the PR title and
  the version bump became invisible in the merge history. A new tier ahead of
  the ladder matches `^chore\(release\):` and wins outright regardless of
  commit order; ordinary non-release `chore:` commits are still excluded, so
  the substantive-commit tier is unaffected. Relatedly,
  `release-tag.yml` now emits a `::warning::` when a push to `main` whose
  subject was *not* recognized as a release commit nevertheless carries a
  `pyproject.toml` version that differs from the latest `vX.Y.Z` tag on
  `origin` — the silent-skip arm of the tagging guard is now observable
  instead of failing quietly.
- **`dev-queue wait` no longer fires false ATTENTION during a normal
  inter-stage handoff (#1557):** mid-wait-reap detection previously fired
  exit `3` (`reaped_awaiting_redispatch`) on the bare observation that
  `session_id` went non-None→None — exactly what a normal stage-boundary
  advance also produces. Detection now requires `reap_proposed_at` evidence
  on the prior session, matching the existing `BLOCKED_ON_USER` reap-detection
  pattern (#542).

### Documentation

- **Codex fix-loop cost posture for metered plans (#1549):** documents the
  worst-case codex-invocation count with the fix loop enabled — up to
  `6 × review_pass_size + 5` calls (29 for a small-tier ticket, 59 for
  large-tier) — versus `1 × review_pass_size` with it off, and recommends
  operators on a metered codex/GPT plan leave the fix loop disabled
  (already the default) until that worst case is checked against remaining
  billing-period quota.
- **CLAUDE.md's quality-gate list was missing CI's smoke-import step
  (#1565):** the list claimed to mirror "the first five" CI gates, but CI's
  `.claude/scripts/check_imports.py` smoke-import step wasn't listed at
  all — a contributor following the list verbatim could go green locally
  and red in CI with no documented reproduction command. Added as gate 5
  (CI order, gates renumbered 6-9), with a new note on the separate
  `package-smoke` CI job that has no local equivalent. Also corrected: the
  pre-commit-hooks claim said hooks enforce "gates 1-5"; it's actually
  gates 1-4 (gate 6, the hook suite itself, enforces those) — gate 5 has no
  hook and runs only in CI and this list.
- **`CONFIG_REFERENCE.md` corrected against the code it documents (#1565):**
  `orchestrator.default_ceiling` was shown as `2` inside a block explicitly
  framed "created with defaults" — the actual code default is `1`. The
  `operator_channel_forward` default event list — also framed as showing
  defaults — was missing `gate.auto_approve_held` (#1160) and
  `gate.ssh_key_bypassed` (#1437), telling operators those events do *not*
  forward by default when they do. `default_finalize_gate` (#1160) and
  `diagnostics_retention_hours` (#1239) existed in `OrchestratorConfig` but
  were entirely undocumented; both are now included with their defaults and
  semantics.
- **Stale flat-module citations retargeted across commands, skills, and
  CLAUDE.md (#1565):** nine citations in
  `.claude/commands/auto-dev-finalize.md`, `auto-dev-intake.md`,
  `auto-dev-review.md`, plus `.claude/skills/cw-session-watch/SKILL.md`,
  `sprint-buildout/SKILL.md`, and CLAUDE.md still pointed at flat modules
  that no longer exist (`auto_dev_result.py`, `dispatch.py`,
  `reconcile.py`) — retargeted to the real package paths
  (`auto_dev_result/schema.py`, `dispatch/routing.py`,
  `dispatch/gating.py`, `reconcile/`), with brittle line-number citations
  replaced by symbol/section anchors.

## [1.24.0] - 2026-07-27

### Added

- **Codex fix-loop scope-violation gate — `CODEX_FIX_SCOPE_VIOLATION` +
  sensitive-files manifest (#1464).** The first enforcement gate on the
  autonomous commits the codex fix loop (#1392) makes: a fix-cycle change parks
  only when it both (a) touches a path outside the cycle-0 reviewed diff's file
  set and (b) matches the new `.claude/sensitive-files.yml` manifest — an
  in-scope sensitive edit or an out-of-scope non-sensitive addition still
  passes. `_porcelain_changed_paths` is a rename-aware `git status --porcelain`
  parser using `--untracked-files=all`, so a wholly-new directory reports its
  individual files instead of collapsing to `?? dir/` and blinding the match.
  The park reason is deliberately kept out of `_CATEGORY_TO_REASON` — a
  successful-but-out-of-policy fix is a distinct axis from a review finding.
  Manifest entries are dual-form (glob + bare prefix) so both the small
  (fnmatch) and large (substring) tier match contracts are covered by one file.
- **`skills-commands-drift` doctor check (#1514):** `cw doctor` now compares
  this repo's git-tracked `.claude/skills` / `.claude/commands` — the
  authoritative copy a dispatched worker loads from its worktree — against the
  `~/.claude` global install those paths symlink to. Because both are single
  top-level symlinks, `readlink -f` on a child path proved nothing about
  whether the trees agreed, and the silent divergence had already produced
  three wrong-repo verdicts. New leaf module `src/cw/doctor/skills_drift.py`.
- **`ssh_key_gate_enabled` operator escape hatch (#1437):** new
  `OrchestratorConfig` field (default `true`, gate stays enforced) plus a
  `SSH_KEY_GATE_BYPASSED` event emitted when dispatch proceeds with the gate
  disabled, so a bypass is never silent.
- **`cw dev-queue approve --post-marker` (#1419):** `approve` can now post the
  `<!-- auto-dev-plan-approved -->` human-signoff marker it previously only
  assumed, with dedup, a warn path, and fail-closed behavior. Without it, LARGE
  plans re-parked in an approve↔replan loop because the marker the next attempt
  looked for was never written.
- **`ClientConfig.codex_fix_loop_enabled` (#1465):** per-client gate for the
  codex fix loop, forwarded by `CodexExecutor.spawn`. **Defaults to `False`** —
  the autonomous fix loop shipped in 1.23.0 (#1392) is opt-in per client, not
  on by default. When disabled, a blocking cycle-0 review returns
  `run_review`'s result unchanged with zero fix invocations — the checkpoint-2
  prerequisite.
- **Release-notes checkpoint step in `release-tag.yml` (#1513):** an
  observation-only step after "Create GitHub Release" records, in the job
  summary and as an annotation, which notes source actually shipped —
  CHANGELOG-derived, autogenerated fallback, or no release-creation action
  because the release already existed. It adds no outputs, changes no existing
  step, and never asserts a cause for a mismatch.

### Fixed

- **Release tagging no longer silently no-ops (#1483):** the `release-tag.yml`
  guard regex only accepted `chore(release): vX.Y.Z` subjects, but the actual
  release process authors `chore(release): bump version to X.Y.Z`. The regex
  failed to match, emitted `match=false`, and every downstream step — tag
  creation, release creation — was skipped with no error. This bit both v1.22.3
  and v1.23.0, each of which needed a manual tag push after the fact. The
  alternation now accepts both conventions, and a non-matching release-shaped
  subject fails loudly instead of skipping.
- **SSH preflight no longer stalls the whole fleet on a false negative
  (#1436):** the probe read `SSH_AUTH_SOCK` only and ignored an `ssh_config`
  `IdentityAgent` directive, so an operator with a working agent configured
  that way tripped `ssh_key_gate` for every dispatch. The probe now resolves
  `IdentityAgent` via `ssh -G` before falling back to the `ssh-add -l` check.
- **`session.needs_attention` now fires on approval-gate parks (#1257):** the
  contract documented at `docs/headless-contract.md:499` was false — four park
  sites in `claim.py` (codex-capability gate, stale-worktree dirty-park
  pre-spawn guard, stalled-headless dirty-worktree revert, attempt-cap block)
  transitioned to `BLOCKED_ON_USER` silently. `_park_running_task_blocked_on_user`
  now takes a breadcrumbs param and folds the `SESSION_NEEDS_ATTENTION` emit
  into the shared helper, so every park signals through one path.
- **Finalize no longer strands work in a local-only worktree (#1414):**
  GEN-5343. Step 4c.2 merged `origin/main` into the feature branch and then
  delegated to `/prep-pr`, whose quality gates can run up to 5400s — a timeout
  anywhere in that window left the merge commit unpushed and the branch
  reachable only from the worktree. The branch is now pushed immediately after
  the merge, before delegation.
- **`_route_blocked_result_to_task`'s catch-all now respects transcript
  liveness (#1406):** the FAILED/abandoned branch applied its routing without a
  liveness check, so an actively-working session could be routed terminal off a
  stale read. Adds the liveness veto the sibling paths already had (alternate
  path from #1281).
- **`signal_stop` no longer leaks a live daemon worker on a terminal-FAILED
  landing (#1273):** `SentinelRouteOutcome.routed` conflated a genuine terminal
  landing with the #986 stage-mismatch refusal, so the daemon stop never fired
  for the former. A `landed_terminal` discriminator — set only in the
  `BlockedResult`-on-`RUNNING` arm of `_apply_sentinel_to_task`, derived from
  `_route_blocked_result_to_task`'s own return value — separates the two.
- **Live sessions bearing a door-refused foreign result now complete (#1470):**
  a headless DAEMON session whose `last_result` already carried a terminal
  sentinel from another authority (e.g. an out-of-band `cw result emit`, which
  by contract never flips `session.status`) sat ACTIVE/IDLE forever, falling
  through the budget/salvage/retry-cap chain every tick and re-offering itself
  to a first-writer-wins door that silently refused, with no bounded cap. A new
  `COMPLETE_FOREIGN_RESULT` detect-phase guard — after `SKIP_PARKED`, before the
  budget gate — completes the session the same tick directly from
  `session.last_result`, with no new door write, so RFC 0012 first-writer-wins
  is preserved. An unroutable foreign result still short-circuits the wasted
  transcript re-parse but is not completed.
- **`blocker.reason` now propagates to queue state and the attention formatter
  (#1511):** new `TicketTask.blocked_reason`, stamped and cleared by
  `transition_task_status`, carrying the reason off a well-formed
  `blocked`/`merge_gate_blocked` sentinel — distinct from
  `last_blocked_result`'s malformed-sentinel diagnostic dump.
  `DEV_QUEUE_SCHEMA_VERSION` 21 → 22 with a default-filling migration.
- **Plan drafts persist across blocked headless attempts (#1510):** complex
  plans thrashed against the 1-revision headless cap — nothing survived the
  session, so each round regenerated from scratch and surfaced a fresh,
  legitimate MUST_FIX. Stage 1 now writes `.cw/plan-draft.md` when Step 1f.3
  exits blocked with `plan_unreviewable` or `plan_unsound`, and a retry resumes
  from Step 1a instead of starting over. `.cw/plan.md` (the Stage-2
  implementation contract) is untouched: still written only by Step 1g, which
  best-effort clears the draft on success, as does the Step 1e `no_op` exit; a
  supersession guard in Step 1a ignores the draft whenever `.cw/plan.md`
  already exists, regardless of timestamps. A draft resume is recorded in
  `friction_highlights` — the only sentinel-visible signal, since `plan_source`
  stays `generated`.
- **Step 1a merges a later operator comment into an already-posted plan
  (#1515):** the existing-plan-plus-later-resolution case had no merge branch,
  so the posted plan was discarded, regenerated, and forced through a second
  approval round. Step 1g's `## Decisions` fold — previously scoped to the
  interactive path only — was broadened to cover the new headless re-entry, so
  the resolved answer can't silently fail to land.
- **Behind-only origin drift no longer blocks the next ticket at pre-flight
  (#1434):** when a wave PR merged, the base checkout was not auto-fast-
  forwarded, and the following ticket failed pre-flight with
  `local_main_diverged_from_origin` until an operator ran a manual refresh-all.
  Step P3 now does a bounded wait-and-recheck for the behind-only case.

### Changed

- `reconcile/stalled.py` (1601 lines) split into the `cw.reconcile.stalled`
  package per `ARCHITECTURE.md` §7 principle 6 (module-size / package-split:
  modules stay under ~1000 lines) — `_detect` / `_mutations` / `_events` /
  `core` submodules behind a re-exporting `__init__` that preserves the
  historical import surface plus `_deps`, so existing patch targets keep
  resolving (#1484). Pure move: all 29 top-level definitions carried over
  byte-for-byte, verified by AST source-segment comparison against the fork
  point. Fast-follow #1512 strengthens the gh-prepass test to prove its
  `_detect_stalled_candidates` monkeypatch actually fired — it previously
  passed green even if the target regressed to the pre-#1484 bare path, which
  patches a decoy binding.
- `_validate_existing_result_for_routing` and the isinstance/status routing
  ladder (now `_foreign_result_target_queue_status`) promoted from
  `concierge.py` to `reconcile/_shared.py` so `stalled.py` can reuse them
  without a cross-module private import (#1470); behavior unchanged.
- `tests/test_codex_review.py` (1456 lines) split into per-submodule files
  mirroring the `cw.codex_review` package — `_const` / `_diff` / `_context` /
  `_roles` / `_verdict` / `core` — with shared doubles extracted to
  `tests/_codex_review_helpers.py`, mirroring `tests/_reconcile_helpers.py`
  (#1473). Pure move, no assertion changes.

## [1.23.0] - 2026-07-23

### Added

- **Unified result publishing — one door, per-backend harvest authorities
  (RFC 0012, #1446, milestone v1.23.0).** Every `Session.last_result` write in
  `src/cw/` now routes through a single importable door in `cw.result`:
  - `emit_result()` / `emit_result_locked()` extracted from the `cw result
    emit` CLI, with domain exceptions (`EmitValidationError`,
    `EmitSessionNotFoundError`) and a typed `EmitOutcome` (#1455).
  - `Session.last_result_source` provenance enum (`emit_cli`,
    `stop_hook_harvest`, `executor_direct`, `git_synthesis`,
    `salvage_transcript`; `None` = pre-migration) and first-writer-wins
    arbitration: the door refuses to overwrite a terminal result, logs the
    collision with both sources, and returns the existing result (#1456).
  - Writer migrations: the Stop-hook transcript harvest (#1457, including a
    discriminated `AutoDevResult | BlockedResult` union so parser-synthesized
    blocked results pass the door), CodexExecutor/LocalExecutor direct writes
    (#1458), and reconcile git-synthesis + transcript salvage (#1459, via a
    pure `emit_result_on()` that batched reconcile sweeps call without
    double-save clobbering; door refusals short-circuit salvage completions).
  - Retirement of `persist_last_result` and the dead `stdout` event-payload
    branch in dispatch (#1460), and a source-scan guard test that fails on
    any `last_result` assignment outside the door module, with a
    self-documenting allowlist for park markers, routed-sentinel advances,
    rescue bookkeeping, and the requeue reset (#1461). The harvest-authority
    model and provenance enum are documented in `docs/headless-contract.md`.
- **Codex review fix-loop** (#1392): the codex review backend now drives a
  real fix loop — accepted MUST_FIX findings feed a second write-capable
  `codex exec --sandbox workspace-write` invocation plus an in-process
  commit, followed by a full re-review against a freshly captured diff;
  shared 7200s deadline with floor-gated cycles, cap 5 with escalation at
  3+, disposition tracking by dedup key, and cycle-0-snapshot
  `must_fix_initial` semantics per the headless contract. Review roles stay
  read-only.
- **Bounded reconcile vetoes:** consecutive park-veto counter +
  `park_veto_cap` for the stalled-session liveness veto (#1445), and the
  sibling `consecutive_sentinel_mismatch_vetoes` counter +
  `sentinel_mismatch_veto_cap` for the phantom sentinel-stage-mismatch veto
  (#1449) — cap-exhaustion escalates via `SESSION_NEEDS_ATTENTION` instead
  of looping silently, including under `signal_only`.
- **`ARCHITECTURE.md`** (#1451): repo-root architecture document with
  numbered `§7 Principles` / `§8 Anti-patterns` sections, making the Plan
  Soundness Reviewer's Tier-1 codified-violation check enforceable (it was
  previously vacuous).
- **Per-stage idle-watchdog budgets** (#1061): `idle_watchdog_by_stage`
  config field + resolver.
- **`host_session_budget`** config field and dispatch skip-reason (#1444).

### Fixed

- **Wall-clock reaps no longer kill actively-working sessions** (#1471): a
  transcript written within the liveness window earns a hard grace veto that
  is not charged against `park_veto_cap`, ending same-night token loss from
  liveness-blind budget kills.
- `Blocker.details` now carries the rendered verdict on MUST_FIX blocks
  (#1390) and a failure summary on `CODEX_REVIEW_PARTIAL` (#1439);
  `_post_review_comment` gh failures are logged instead of swallowed (#1391).
- Review-gate worktree path keyed on `$CW_SESSION` with INT/TERM traps and
  exit-status checks (#1443).

### Changed

- `codex_review.py` (1042 lines) split into the `cw.codex_review` package —
  `_const` / `_diff` / `_context` / `_roles` / `_verdict` / `core` submodules
  behind a pure re-export `__init__` (#1462); move-only, consumer imports
  unchanged.

## [1.22.3] - 2026-07-21

### Fixed

- **`cw worktree gc`'s default all-clients run no longer silently truncates
  on a per-client failure** (#1389): the per-client loop had no failure
  isolation — an exception while processing one client aborted the whole
  sweep, silently skipping every client ordered after it (e.g. 16
  git-registered worktrees on one client going completely unexamined with no
  error, skip line, or summary). Each client's GC pass is now wrapped so a
  failure prints `[<client>] ERROR — <reason>` and the sweep continues to the
  next client; a `[<client>] N examined / M skipped` summary line makes a
  short/incomplete per-client pass visible instead of reading as a complete
  sweep. The same isolation applies uniformly to an explicit `--client X`
  invocation — a single-client run that fails now prints `[X] ERROR — ...`
  and exits 0 instead of raising an unhandled traceback. Exit code
  intentionally stays 0 on partial failure this round (see #1399 for the
  deferred exit-code-contract decision).
- **`_claim_next_pending` no longer starves younger pending tasks behind an
  attempt-capped task** (#1248): the plain pending-scan used to `return None`
  the instant it hit a task at the global attempt ceiling, abandoning the
  rest of the sorted pending list for that tick. On a `max_parallel: 1` lane
  this was indefinite head-of-line starvation — the capped task parks
  `BLOCKED_ON_USER` (occupying the lane's only slot) while a claimable task
  sorted behind it is never reached. The attempt-cap branch now `continue`s
  the scan instead of returning, matching the backoff branch immediately
  above it.
- **Diagnostics bundle filenames no longer overwrite on repeat failures**
  (#1330): a diagnostics bundle filename used to be
  `<role-slug>-<reason>[.json|-schema.json|-output.json]` with no
  disambiguator, so a second same-role/same-category failure within one
  session silently clobbered the first's bundle files. Filenames now include
  the failure's `occurred_at` microsecond timestamp
  (`<role-slug>-<category>-<timestamp>...`), so every failure gets its own
  set of files.
- **`cleanup_expired_diagnostics` no longer walks the filesystem on every
  dispatch tick** (#1330): the sweep is now internally throttled to at most
  once per hour via a sentinel file under `state_dir()`, independent of the
  configured retention window.

### Documentation

- **Aider `edit-format` guidance for the local backend** (#1204): documents
  that aider's `whole`-mode default for model ids it doesn't recognize (i.e.
  most non-Claude models) can regenerate the entire target file on every
  edit and blow a stage timeout — a symptom that looks like a model/timeout
  failure rather than the real cause. Operators should set
  `edit-format: diff` in `~/.aider.conf.yml` (or `AIDER_EDIT_FORMAT=diff` in
  the dispatcher's own environment before it starts) to force `diff` mode.
  Doc-only — no `src/cw` changes; edit-format policy stays with aider's own
  config/env precedence rather than a new `cw` passthrough flag.

## [1.21.0] — 2026-07-17

Dispatch-latch hardening plus installer ownership of subagents. The two
`*_fired_at` latches stop recipe re-dispatch storms, `disallowed_mcp_tools`
moves worker tool policy from a tracker heuristic to explicit operator config
(**see MIGRATION below**), and cw's installer now owns agent definitions
outright.

### Added

- **Subagents install globally alongside commands and skills** (#1278):
  `scripts/install-skills.sh` now installs `.claude/agents/*.md` into
  `~/.claude/agents/`, tracked in the same manifest and covered by the same
  manifest-scoped prune invariant (an agent present only in the destination is
  never pruned). `EXCLUDED_AGENTS` withholds experiment-scoped agents from the
  global install, mirroring the existing `EXCLUDED_COMMANDS` precedent. cw is
  now the single source of truth for agent definitions, which previously lived
  as a drifting duplicate set in the `global-claude` checkout.
- **`auto_fix_ci_fired_at` latch + schema v16→17** (#1205): the `auto_fix_ci`
  recipe now re-dispatches once per ci-failing episode instead of spawning a
  worker session on every reconcile tick until hydration catches up.
- **`address_review_fired_at` latch + schema v17→v18** (#1206): the
  `address_review` recipe now dispatches once per changes-requested episode
  instead of re-dispatching an `/address-review` session on every reconcile
  tick until a human re-reviews.

### Changed

- **Daemon worker MCP-tool restrictions are now operator-configurable.** The
  hard-coded, tracker-gated block that stripped Linear MCP tools from
  `github-issues`-client DAEMON workers (added in #726 to avoid a headless
  Linear-OAuth stall) is replaced by a global `disallowed_mcp_tools` list on
  `OrchestratorConfig` (`~/.claude-workspace/orchestrator.yaml`), default empty
  and applied uniformly at both DAEMON spawn chokepoints. cw no longer decides
  tool availability from a tracker heuristic; the operator declares the exact
  deny patterns. **MIGRATION:** any `github-issues` client that relied on the
  old automatic block must now set
  `disallowed_mcp_tools: ["mcp__plugin_linear_linear__*"]` explicitly, or its
  workers will have Linear MCP tools available (a Linear-tracked ticket
  mis-routed to such a client previously blocked at pre-flight with zero Linear
  tools). The single `--disallowed-tools=` token form (#733) is preserved.
- **Premise gate gains a self-verified-→-proceed path** (#1192): the auto-dev
  plan stage's premise contract now distinguishes evidence quality instead of
  treating every unverified factual claim identically. A premise the
  plan-stage agent settled itself with authoritative evidence (official docs,
  `<tool> --help` output, source, or a quoted command + its verbatim output
  from this session) is recorded under a new `## Self-Verified Premises` plan
  section and `friction_highlights`, and the run proceeds; a premise with
  absent, ambiguous, self-contradictory evidence, or one turning on operator
  intent still parks with `premises_pending_verification` exactly as before.
  Headless-only, mirrors the existing ambiguity `Recommendation: ADOPT | PARK`
  fast path. Skill-markdown only — no `src/cw` or schema changes.

## [1.20.0] — 2026-07-15

RFC 0011 availability- & counterparty-aware holding — wave-0 seams plus the
first two epic tickets, all shipped dark or naturally inert (the counterparty
axis has no live "external" producer yet, so the new park class and idle-reap
exemption only fire once a later ticket wires real PR-author comparison).
Alongside it: groundwork for a native `/sprint-buildout` RFC→ticket pipeline
(`cw.sprint` parser, config/plan builder, gh creation helpers — no `cw sprint`
command yet, that lands with the remaining tasks), two webhook/config security
hardenings, and a batch of dispatch/reconcile correctness fixes surfaced while
dogfooding the sprint's own dispatch.

### Added

- **RFC 0011 S1 — counterparty axis + operator self-identity** (#1153):
  `derive_counterparty` (self|external), `ClientConfig.operator_github_login`
  override, and `cw.gh.current_gh_login` promoted to a public contract. Always
  resolves "self" today — no candidate-selection path can reach a PR authored
  by anyone but the operator yet.
- **RFC 0011 S2 — native review-requested register** (#1154): a `WatchedPr`
  model (schema v14→15) for externally-requested PRs, `register_watched_pr`,
  watched-PR hydration wired into `hydrate_pr_states`, a `review_requested`
  webhook event, and a new `cw review register` CLI command.
- **RFC 0011 A1 — `awaiting_operator` park class** (#1155):
  `OPERATOR_UNAVAILABLE_BLOCKER_REASONS`, a distinct axis from
  `FINALIZE_REGRESS_BLOCKER_REASONS` meaning "operator/dependency unreachable"
  rather than "leg is broken." `push_auth_failed` (#1049) is retro-classified
  as the first instance.
- **RFC 0011 B1 — external-counterparty idle-reap exemption** (#1158): a
  DAEMON session idling while reviewing a teammate's PR now escalates to the
  operator via `SESSION_NEEDS_ATTENTION` instead of being silently
  parked/reaped.
- **`request_reviewer_fired_at` latch + schema v15→16** (#1197): the
  `request_reviewer` recipe now fires once per no-reviewer episode instead of
  re-requesting on every reconcile tick.
- **`cw-deps` dependency drift check** (#1077): `cw doctor` now warns when the
  running `cw` interpreter is missing a distribution declared in the source
  `pyproject.toml` — the drift class that crash-looped `cw dev-queue serve`
  after #1075 added `psutil` without a venv resync.
- **`cw dev-queue requeue --from-failed`** (#1190): a FAILED row whose
  underlying session actually completed clean now has a CLI path back to
  PENDING, mirroring the existing `--from-cancelled` escape hatch.
- **Sprint-buildout groundwork** (#1174, #1193, #1209): `cw.sprint`'s
  RFC→ticket parser (`docs/rfcs/TEMPLATE.md` as the strict input contract),
  `BuildoutConfig`/`build_plan`, and gh issue/milestone creation helpers —
  foundation tasks for an upcoming `cw sprint plan|apply` command; the CLI,
  idempotent apply, and acceptance fixture are not in this release.
- **`ConfigValidationError` + `extra="forbid"` on config-facing models**
  (#1200): a typo'd `clients.yaml`/`orchestrator.yaml` key (e.g.
  `review_recipies`) now surfaces as an actionable error at load time instead
  of silently resolving to a hardcoded default.
- **`CodexExecutor` parses real findings** (#1203): codex review counts now
  come from structured `--output-schema` JSON output instead of a hardcoded
  clean review on every exit.
- **ADR-0012 — cw never grants a GitHub review approval** (#1199): documents
  the invariant and adds a guard test scanning for the GraphQL/REST call
  shapes that would violate it.

### Fixed

- **`/pr-event` default-denies when the HMAC secret is unset** (#1127):
  previously fell through unauthenticated; now returns 401 unless
  `--allow-unsigned` is explicitly passed to `cw pr-channel serve`.
- **Plan-review marker comments now require an authorship match** (#1128):
  `fetch_approved_plan_comment` no longer trusts a "plan reviewed" marker
  comment posted by anyone other than the authenticated `gh` identity.
- **`ticket_id` charset widened to permit `#`** (#1184): the #1129 validator
  rejected `repo#N`-shaped ids already live in production (e.g.
  `redact-api#1`), which would have taken down the dev queue for every client
  on the next upgrade since one bad row fails the whole store's validation.
  `#` is now percent-encoded only at the one sink where it's actually
  dangerous (a `gh` API URL path segment).
- **Later-stage sentinel self-escalation walks the stage pointer forward**
  (#1149): a sentinel mapped to a later pipeline stage now advances
  `task.stage` one rung at a time instead of silently no-op-ing — the fix for
  the 76-event Stop-hook storm on session `cbfdc122`. Refusal loops now latch
  instead of re-proposing the same doomed candidate every tick.
- **`SESSION_NEEDS_ATTENTION` now emits on every `blocked_on_user` park**
  (#1117): previously only Rule 2 emitted attention; Rule 3b
  (`merge_pending`), the Rule 5 fallthrough, and Rule 6 (unparseable
  sentinel) parked silently.
- **Transcript liveness derives from the last content-bearing record, not
  mtime** (#1076): Claude Code's metadata-only transcript writes (ai-title,
  permission-mode, etc.) no longer reset a stalled session's idle counter and
  mask a real stranding.
- **Salvage LOW path merges into `last_result` instead of replacing it**
  (#1105): a wholesale replace was destroying pre-existing keys (`status`,
  `review`) that `cw dev-queue approve` depends on to detect an approval gate.
- **`events._parse_lines` tolerates an unknown event type** (#1210): a line
  written by a newer producer no longer crashes `read_events`/`prune_events`;
  only skipped and summarized in one warning per call.
- **`approve` on an unreviewed plan re-parks at PLAN, not IMPL** (#968): a
  Large-scope plan approved before its quality review ran previously advanced
  straight to Stage 2 against an empty `.cw/plan.md`.
- **Forbidden-area classification inspects diff content, not just path**
  (#1104): a `.github/workflows/**` change with no actual pipeline-logic diff
  no longer permanently sticks a ticket at large-tier; Stage 3 can one-time
  downgrade a Stage-1 false positive.
- **Push-path PR hydration recomputes `attention_state`** (#1196): a
  webhook-driven update previously carried the prior `attention_state`
  forward unchanged instead of re-deriving it from the overlaid facts.
- **`aider` stdout/stderr captured to a per-run log file** (#958): a
  died-without-committing failure previously surfaced with no diagnostic
  text at all.
- **`ship-it` PR title no longer wins from TDD scaffolding commits** (#1208):
  title derivation now prefers a substantive `feat`/`fix`/`refactor` commit
  over a `test`/`docs`-only one.
- **Real state-write guard + dev-queue backup rotation** (#1017): writes to
  the real (pre-monkeypatch) state/config dirs are refused under pytest, and
  `save_dev_queue()` now rotates a timestamped backup before every write.
- **`AutoDevResult` empty-item filtering extended** (#1130): the existing
  blank-item guard now also covers `commits`, `friction_highlights`,
  `next_actions`, `Health.shortcuts`, and `AgentHealthEntry.agent_id`.

## [1.19.0] — 2026-07-12

RFC 0010 native review-monitor — a native, event-driven port of the global
`/review-monitor` skill into cw's `reconcile()` loop as config-gated **review
recipes**. Four recipes (`address_review`, `auto_fix_ci`, `request_reviewer`,
`escalate_merge_block`) detect a PR's attention-state and act on it — dispatch a
fix, request a reviewer, escalate a merge block — each emitting auditable
`PR_ACTION_TAKEN`/`PR_ACTION_FAILED` events. Ships **dark** behind a master
`review_recipes_enabled=False` switch with a per-lane enablement map, so a fresh
install auto-does nothing. Includes two finalize-pipeline hang fixes discovered
while dogfooding the sprint's own dispatch.

### Added

- **RFC 0010 P1 — detect-only `address_review` recipe + `review_recipes.py`
  skeleton** (#1096, #1107): the detect→act module (modeled on `concierge.py` /
  `gate_recipes.py`) that reads a PR's `attention_state` from `pr_hydrate.py`'s
  `_compute_attention_state`. Detect-only first; inert behind the master switch.
- **RFC 0010 P2 — `PR_ACTION_TAKEN` / `PR_ACTION_FAILED` events + `address_review`
  act-phase** (#1097, #1121): the act phase re-dispatches a `changes_requested`
  PR, emitting the durable event *before* mutating and a `_FAILED` correction on
  error (the concierge fail-safe pattern).
- **RFC 0010 P3 — per-lane `review_recipes` config gate** (#1098, #1115):
  `LaneConfig.review_recipes` + `TicketTask.review_recipes` +
  `resolve_review_recipe_enabled()` 3-tier precedence (ticket > lane >
  global default-off), mirroring `resolve_gate_recipe_enabled`.
- **RFC 0010 P4 — remaining recipes** (#1099, #1123): `auto_fix_ci` (re-dispatch
  on CI failure), `request_reviewer` (driven by a repo-committed
  `review_strategy` key in `.claude/project-config.yaml` — modes
  `ci | repo_owner | reviewer_team`, default `ci`), and `escalate_merge_block`
  (one-shot-per-episode via a new `escalate_merge_block_fired_at` latch). Adds
  `resolve_review_strategy` (`review_strategy.py`), an `add_pr_reviewer` gh
  helper, a `cw doctor` WARNING on a misconfigured `review_strategy`, and retires
  the coarse `pr.ci_failed` / `pr.review_received` orchestrator rows. Dev-queue
  schema v13→14 (additive).
- **RFC 0010 P5 — ported review-monitor operational lessons** (#1100, #1125): the
  47 dated lessons from the global `review-monitor` skill audited against the
  native port — `# Why:` comments at the guards they justify, regression tests
  for the reproducible failure modes, and a durable `docs/review-recipes-lessons.md`
  index tagging every lesson applies / N-A with where it landed.

### Fixed

- **Finalize isolation gate made non-skippable** (#1122): the `/auto-dev-finalize`
  `#766` dispatch-detection was skippable prose after the spawn instruction; a
  headless finalize defaulted to `isolation:"worktree"`, collided with the live
  dispatch worktree, and hung ~40 min. Folded into mandatory numbered Steps
  4c.1/4c.2.
- **Finalize spawn moved out of the Step 4c intro** (#1124): #1122 numbered the
  gate but left an actionable spawn instruction *leading* Step 4c, so a headless
  finalize (even on Sonnet) still executed the spawn before reaching the gate and
  hung on the same collision. Step 4c's first actionable line is now the gate
  check; the spawn moves to 4c.2. Validated end-to-end on P5's own finalize.
- **`uv.lock` re-locked as part of the cut** (#1101): the v1.18.0 release left
  `uv.lock` lagging, tripping `main_checkout_drift`; this cut re-locks.

## [1.18.0] — 2026-07-09

RFC 0009 gate-recipe automation — the first event-driven auto-actor. Two
config-gated "gate recipes" auto-clear the two operator-approval gates that an
operator was clearing *mechanically* — a clean Stage-3 review and a clean
Stage-1 plan — whenever the pipeline's own structured evidence already says
"clean." Ships **opt-in** behind a master `gate_recipes_enabled=False` switch
with per-lane enablement, so a fresh install auto-approves nothing. Plus two
model-cost fixes (the impl and plan stages no longer default to Opus) and
assorted finalize/install hardening.

### Added

- **RFC 0009 gate recipes — `auto_approve_clean_review` + `auto_adopt_clean_plan`**
  (#1065, #1078): a detect→act reactor (modeled on `concierge.py`) that
  auto-clears a `review_pending_approval` gate when the review is clean
  (`must_fix_initial=0`, `deferred=0`, `recommendation=PROCEED`,
  `forbidden_touched=false`) and a `plan_pending_approval` gate when both plan
  signoff markers are present. Emits an auditable `gate.auto_approved` event
  (carrying a `predicate_snapshot`) *before* mutating, forwarded to the operator
  channel; fails safe via `gate.auto_approve_failed` + a self-clearing latch.
  Behind the master `gate_recipes_enabled=False` opt-in.
- **Per-lane gate-recipe enablement** (#1067): `LaneConfig.gate_recipes` +
  `TicketTask.gate_recipes` + `resolve_gate_recipe_enabled()` 3-tier precedence
  (ticket > lane > global default-off), mirroring `resolve_signoff`. Dev-queue
  schema v12→13 (additive, non-destructive).
- **Behavioral `reconcile()`-tick integration test for the gate recipes** (#1088):
  drives a full reconcile tick with the switch enabled end-to-end (clean review
  auto-approved, clean plan auto-adopted, `GATE_AUTO_APPROVED` emitted). Plus
  shared `_newest_by_created_at` (dev_queue) and `post_issue_comment` (gh)
  primitives extracted from duplicated call sites.
- **Event catalog entries for `gate.auto_approved` / `gate.auto_approve_failed`**
  (#1087).

### Fixed

- **Impl agent no longer hardcodes Opus** (#1079): the Stage-2 implementation
  agent's model is resolved from the ticket's scope tier (Small→Sonnet,
  Large→Opus) instead of unconditionally Opus — matching the documented model
  matrices and cutting Opus spend on every small-scope ticket.
- **Plan agent runs Sonnet, not Opus** (#1084): the Stage-1 plan agent is Sonnet
  so the plan review is calibrated to the weaker model's output (the
  plan-revision agent was already Sonnet).
- **Gate recipe could clear an `AWAITING_OPERATOR_SIGNOFF` gate it never
  validated** (#1083): the act phase now threads the resolved row identity
  through `_approve_ticket_locked` (plus a status assertion) instead of
  re-resolving by `(ticket_id, client)` string key, so a newer duplicate
  signoff row can no longer be cleared by a review recipe.
- **`--headless` now propagates into finalize's `/prep-pr`** (#1074, #1071).
- **Cross-platform LocalExecutor liveness** (#921): a single psutil code path
  replaces the Linux-only `/proc` read, with a schema migration clearing stale
  liveness handles.
- **`mypy .` scoped to the CI gate** (#1064).
- **Project-scoped `/ship-it` no longer installed globally** (#1090).

### Changed

- RFC 0009 design doc + errata: lock-free approve helper, marker-read reality
  (#1068).

## [1.17.0] — 2026-07-08

Finalize-reliability wave: eliminates the `needs_salvage` false-block class
that made successful ships look like failures, closes the primary-checkout
leak and the push-auth silent-death in finalize, and adds per-stage timeout
axes — plus the accumulated recovery-gap wave.

### Added

- **`headless_timeout_by_stage` resolution axis** (#1020): per-stage
  wall-clock budgets (plan 3600 / impl 4200 / review 7200 / finalize 5400s)
  so long review/finalize passes are not reaped on the flat global budget.
- **`cw dev-queue requeue --from-cancelled`** (#1018): escape hatch to
  recover a CANCELLED ticket (forward/same-stage only).

### Fixed

- **Finalize `needs_salvage` false-block / salvage deadlock** (#1054):
  `idle.py`'s stage-blind `SALVAGE_GIT` classification raced ahead of the
  finalize-aware `stalled.py` path (900s vs 5400s), parking FINALIZE-stage
  sessions `needs_salvage` and tripping the `park_marker_blocks_salvage`
  deadlock — so a session whose PR had already merged showed
  `blocked_on_user` despite shipping. Idle now defers FINALIZE-stage
  git-branch sessions and consults merged-PR ground truth; the same
  merge-aware check is applied to `rescue_finalize_blocked_sessions`, with
  cross-client `(client, ticket_id)` scoping throughout.
- **Finalize leaked branches into the primary checkout** (#1047): finalize
  Steps 4c / 4d.1 now apply the #766 dispatch-worktree detection (omit
  `isolation: "worktree"` when already in a cw worktree), preventing the
  `git checkout` leak that freshness-gated the whole client.
- **Stale `.cw/context.json` on requeue** (#1046): dispatch invalidates the
  per-worktree context before re-spawn so a requeue's newly-added operator
  resolutions reach the planner (LocalExecutor lane excluded).
- **Push-auth silent death in finalize** (#1049): a git-push auth failure
  (locked SSH key / expired credentials) now emits a `push_auth_failed`
  `blocked_on_user` blocker with a recovery hint instead of dying silently.
- **Rescued-finalize carried context** (#1050): the computed scope tier and
  `plan_source` are now written back onto the task after each stage, so a
  respawned finalize synthesizes a full PR body — and the large-tier idle
  budget (3600s) is finally fed instead of always falling back to 900s.
- **Concierge false-park recovery backoff** (#1030): dead-on-arrival
  detection plus backoff so an instant-death retry loop recovers
  mechanically without operator action.
- **Events inbox prune/rotate** (#856): `cw event prune` plus a doctor
  inbox-size check bound unbounded inbox growth.
- **`cw orchestrate status` recent-events flood + stale `last_stage`
  placeholder** (#854): the human renderer now aggregates consecutive
  `dispatch.tick` events in the "Recent events:" section (a new
  `--raw-events` flag restores the unaggregated stream), and the stale
  `last_stage` placeholder is replaced with a neutral, producer-agnostic
  message.
- **Stage-mismatch sentinel refusal** (#1031): the idle/local/signal_stop
  paths refuse a sentinel whose `stage_reached` disagrees with `task.stage`.
- **Adopt-assumption fast path** (#1032): self-answerable plan ambiguities
  are adopted inline instead of parking for the operator.

### Removed

- **Dead local task-queue (`cw queue`) and stale ROADMAP** (#1051).

## [1.16.0] — 2026-07-07

Post-RFC-0008 reliability wave: false-park elimination, a wrong-stage
sentinel guard, and headless hang mitigations — the operational gaps the
2026-07-03/05 sprint incidents exposed.

### Added

- **Stage-mismatch sentinel guard** (#1019): `_route_staged_decision` now
  validates the sentinel's `stage_reached` against `task.stage` via a new
  `_STAGE_REACHED_TO_STAGE` mapping table before routing; a late or
  replayed sentinel from a previous leg (the #986 incident class) is
  refused with a new `sentinel.stage_mismatch` event and a true no-op on
  the row. Missing `stage_reached` (legacy/`BlockedResult` payloads)
  bypasses the guard. A new `SentinelRouteOutcome` return contract is
  threaded through `_apply_sentinel_to_task` so `reconcile/phantom.py` no
  longer unconditionally completes the session on a refused route
  (orphaned-row hazard); the same gating for `idle.py`/`cli/sessions.py`/
  `local.py` is tracked in #1031.
- **Wall-clock liveness veto** (#976): the stalled sweep re-classifies
  transcript staleness fresh (via `_classify_liveness_bucket`, per-stage
  floors included) before proposing a wall-clock-budget park; a
  demonstrably-alive session is never parked or killed — a new
  side-effect-only `ProposedAction.PARK_VETOED` candidate emits
  `session.park_vetoed` instead. Applies to both AUTO and SIGNAL_ONLY
  lanes; the cap-exceeded park branch is unaffected.

### Fixed

- **Null-disposition BLOCKED_ON_USER parks** (#976): every operator-facing
  park now carries a disposition — `ReapCandidate.paused_status` is stamped
  in the idle/stalled `PARK_BLOCKED_ON_USER` branches, `_apply_queue_mutations`
  threads a disposition at all three call sites, and six bare park sites
  (gh-blocked, salvage, config-error fallbacks, terminal-sibling) are
  normalized. The concierge and escalation eligibility frozensets are
  extended to the new disposition strings so live auto-recovery and the
  45-minute operator-escalation latch keep their coverage.
- **Watchdog systemd unit fails 203/EXEC** (#1027): `cw watchdog install`
  now resolves the absolute path of the running `cw` executable
  (argv[0]-derived with a `shutil.which` fallback; hard error if neither
  resolves) into `ExecStart`/`ProgramArguments` instead of writing bare
  `cw`, which systemd user managers cannot resolve.
- **Body-folded pre-flight resolutions invisible to the plan scanner**
  (#980): `auto-dev-plan` now live-fetches the ticket body on every
  invocation (the #952 rule extended beyond comments) and treats a
  marker-bearing body resolutions section as an authoritative operator
  response channel; body markers are excluded from the multi-marker gate
  tally, and the Step 1c scan-exit comment gets a pinned
  `## Pending Verification Scan` header.
- **Dispatched workers can hang on interactive gh/git prompts** (#979):
  `native_daemon.py:_spawn_clean_env` now unconditionally sets
  `GH_PROMPT_DISABLED=1`, `GH_PAGER=cat`, `GH_NO_UPDATE_NOTIFIER=1`, and
  `GIT_TERMINAL_PROMPT=0` on every `claude --bg` spawn, and worker
  prose (`auto-dev.md`) now requires `timeout 120` on gh/git/curl calls
  and prohibits WebFetch of external docs in headless runs.

## [1.15.0] — 2026-07-07

RFC 0008 (orchestrator push channel) lands in full: queue-event producers,
the operator attention channel, subscribe-first monitoring docs, and the
gate-concierge capstone.

### Added

- **Gate concierge + durable escalation + `cw watchdog`** (#1015, RFC 0008
  capstone): `cw.reconcile.concierge` — a mechanical recovery reactor with
  three recipes (wall-clock false-park requeue, park-marker-poison clear,
  cancelled-row restore), gated behind a new global opt-in
  `OrchestratorConfig.concierge_enabled` (**default `false`**, per
  ADR-0006) with per-recipe `concierge_recoveries` flags
  (merge-with-defaults semantics — omitting a key does not disable it).
  `cw.reconcile.escalation` — a durable escalation latch
  (`escalation_parked_at`/`escalation_fired_at`, flat 45-minute threshold)
  over six judgment gates, emitting a latched `operator.escalation` event
  on the operator channel; `concierge.recovered` is audit-trail only. New
  `cw watchdog` CLI group (`tick`/`install`/`uninstall`/`status`) installs
  a session-independent systemd user timer (Linux) / launchd plist (macOS)
  dead-man's switch. Dev-queue schema v9 → v10.
- **Operator attention channel** (#1002, RFC 0008 W3): operator-relevant
  event filtering over the queue-events SSE channel, configured via
  `OrchestratorConfig.operator_channel_forward` and
  `_DEFAULT_OPERATOR_EVENT_TYPES`.
- **`task.transition` / `task.stage_changed` / `task.deleted` producers**
  (#1000, RFC 0008 W1): queue-row lifecycle events with disposition
  payloads, emitted from `transition_task_status` and friends.
- **`session.liveness_changed` producer** (#1001, RFC 0008 W2): a new
  `cw.reconcile.liveness` sweep classifies each live DAEMON session's
  transcript-mtime staleness into a latched `Session.liveness_bucket`
  (`live` / `stale_15m` / `stale_30m` / `stale_45m`), edge-triggering
  `session.liveness_changed` only on a bucket crossing. Per-stage floor
  overrides (`OrchestratorConfig.liveness_first_bucket_by_stage`) can raise
  the entry-point threshold for a pipeline stage without renaming or
  reassigning the global bucket labels — see `docs/events.md` for the
  floor-suppression semantics. Pure observation: no disposition, no queue
  mutation. `CW_STATE_SCHEMA_VERSION` bumped 12 → 13.

### Fixed

- **Detached-HEAD main checkout misclassified** (#964): dispatch's freshness
  gate now surfaces `freshness_detail=main_detached_head` (with accurate
  checkout advice in the WARN and `dev-queue status` subline) instead of
  falling through to the generic `main_behind_origin` label.
- **Release-tag workflow skipped on squash merges** (#1009): the
  `chore(release):` commit-subject guard now tolerates the PR-number suffix
  GitHub appends on squash merge; v1.14.0 had to be tagged by hand because
  of this.

### Documentation

- **Subscribe-first monitoring** (#1003, RFC 0008 W4): the dispatch runbook's
  monitoring section now leads with operator-channel subscription
  (`task.transition` disposition payloads); the poll ladder is demoted to an
  explicitly labeled fallback. `cw-session-watch` Mode B and `cw-fanout`
  gate-closure consume the pushed events.

## [1.14.0] — 2026-07-06

**Observability sprint Phase 4 (RFC 0007 W2 push + deprecation) — sprint
close.** Zero-latency PR signal via GitHub-webhook push, latch-style
escalation for the silent repeated-skip classes, release tagging automated,
`cw orchestrate watch` formally deprecated. RFC 0008 (orchestrator push
channel) accepted as the follow-on design.

### Added

- **GitHub webhook push producer** (#930, #1005): `.github/workflows/pr-events.yml`
  POSTs `merged` / `ci_failed` / `review_received` wire events to
  `POST /pr-event` through an operator-run relay tunnel; the server verifies
  an HMAC signature (`CW_PR_EVENTS_HMAC_SECRET` env, `X-Cw-Signature:
  sha256=…`, fail-open with a startup warning when unset) and routes pushed
  observations through the same persist/diff/emit path as the poll layer
  (shared `apply_pr_state_observation` extracted from `pr_hydrate`) — push and
  poll dedupe against the same persisted `pr_state`, with a TOCTOU re-read
  fix from review. `COMMENTED` reviews emit without mutating
  `review_decision`; `mergeable` stays poll-only; unmatched PRs no-op.
  Runbook §10 documents the tunnel as operator infrastructure and the
  poll-covers-push-down degradation contract.
- **Consecutive-skip escalation counters** (#996, #1006, closes #974):
  per-client `consecutive_freshness_blocks` (override store) and per-session
  `consecutive_salvage_skips` (state schema v12) — latch semantics (one
  `session.needs_attention` per streak at threshold 5, reset on recovery),
  new `paused_status` values `freshness_gate_blocked` /
  `salvage_skip_escalated`, and a client-header attention badge on `cw board`
  so client-scoped signals are actually visible (the #940 silent freeze now
  pages the board within 5 ticks).
- **Tag-on-release-merge workflow** (#997, #1004): `chore(release): vX.Y.Z`
  commits landing on main are tagged and get a GitHub Release with the
  matching CHANGELOG section automatically — idempotent, version
  cross-checked against pyproject.toml, never force-moves a tag. This release
  is the first to use it.

### Deprecated

- **`cw orchestrate watch`** (#995, #998): prints a deprecation notice to
  stderr on every invocation before launching the board. Board-backed since
  #986 (v1.12.0); removal targeted for the release after v1.14.0. Use
  `cw board`. `cw watch` (the flat table) is unaffected.

### Documentation

- **RFC 0008 — orchestrator push channel** (#999): transition/liveness
  producers + server-side operator attention filter; implementation tickets
  #1000-#1003.

## [1.13.0] — 2026-07-05

**Observability sprint Phase 3 (RFC 0007 W3 — operator signoff gates)**:
`--signoff operator` reliably parks a ticket before ship, code-enforced in
dispatch regardless of worker scope classification (the #926 lesson).

### Added

- **Operator signoff gates** (#990, #991): `TicketTask.signoff` /
  `LaneConfig.signoff` (`Literal["operator"] | None`) and
  `OrchestratorConfig.default_signoff`, resolved ticket > lane > global at
  gate-check time by the new 3-tier `resolve_signoff` (extends the 2-tier
  `resolve_reap_policy` shape). New `QueueItemStatus.AWAITING_OPERATOR_SIGNOFF`
  routed from both REVIEW-exit branches of `_route_staged_decision`
  (`stage_complete` small tier and `review_pending_approval` small-downgrade),
  parked with disposition `signoff_gate`. `cw dev-queue approve` gains the
  clearance arm (advance to FINALIZE, no `gh` call — the ready-flip arrives
  with RFC 0005 C3/C2); large+signoff tickets take two approvals by design
  (scope gate, then ship gate — the first approve says so on stdout).
  `cw dev-queue add --signoff operator`; `signoff` in the tasks `--json`
  contract; dev-queue schema v9 with migration fill. Invalid signoff config
  raises loudly (no fail-safe coercion — coercing would silently disable the
  gate).
- **Occupancy consolidation**: new `OCCUPIED_LANE_STATUSES` constant replaces
  four inline `(RUNNING, BLOCKED_ON_USER)` literals (dispatch lane stats,
  board lane panel, reconcile rescue lookup, `lane rm` guard) — signoff-parked
  tickets hold their lane slot and count as occupying, never as "running";
  the lane breakdown line gains a `signoff=N` field. `cw dev-queue wait`
  treats the signoff park as terminal with a new distinct exit code;
  `requeue` accepts signoff-parked tickets (reject-via-regress lever);
  `move` refuses them; default `status` view shows them.

## [1.12.0] — 2026-07-05

**Observability sprint Phase 2 (RFC 0007 W1 — board consolidation)**: `cw board`
becomes the primary interactive read surface; tui.py shrinks to the `cw watch`
stack per the operator-decided usefulness bar.

### Added

- **Board PR/CI column, session age, attention badges, bounded event feed**
  (#985, #987): per-ticket PR/CI cell rendered from persisted
  `TicketTask.pr_state` (no subprocess in the render path); session-age column
  (session `started_at` → `created_at` fallback); attention/park badges from
  the event bus with first-match precedence `reap_proposed` >
  `needs_attention` > `pr_state.attention_state`, joined on `ticket_id` with
  the #857 bounded-window pattern; new global event-feed panel that aggregates
  consecutive `dispatch.tick` runs (`dispatch.tick ×N over Xm`) *before*
  tailing to the display limit so tick bursts cannot evict real signal
  (absorbs the #854 tick-flood slice); `cw board --raw-events` restores the
  raw stream; `--client` scopes the feed.
- **`cw board --detail`** (#986, #988): session-grouped toggle panel with
  worktree-contention column (`⚠×N` when ≥2 sessions share a path), built on
  the new non-display `cw.session_groups` module (extracted from tui.py per
  RFC 0007 resolved Q4); orchestrate summarizers promoted to public.

### Changed

- **`cw orchestrate watch` repoints to the board** (#986): the client-grouped
  dashboard renderer and its helpers are deleted from tui.py (837 → ~420
  lines; git history is the archive); `cw watch` keeps the flat session table;
  `cw orchestrate status --json` contract unchanged; `--compact`/`--verbose`
  options removed with the DetailLevel machinery. Formal deprecation notice for
  `cw orchestrate watch` lands in Phase 4.
- **`docs/dispatch-runbook.md` routine status reads point at `cw board`**
  (#986); `cw dev-queue status` remains documented for scripting/parseable
  reads (RFC 0007 resolved Q3).

### Documentation

- 2026-07 sprint operational lessons encoded into `cw-fanout` Step 4 and the
  dispatch runbook §7 — liveness-first monitoring, gate workarounds, recovery
  recipes (#984).

## [1.11.0] — 2026-07-05

**Observability sprint Phase 1 (RFC 0007 W2 poll layer + W4 push completion)**:
the orchestrator stops re-deriving PR state every prompt, and workers can push
validated completion results instead of relying solely on transcript parsing.

### Added

- **PR-state hydration in the serve tick — first `pr.*` event producer**
  (#929, #981): throttled (default 150s) `gh pr view` hydration for dev-queue
  tasks with open PRs; persisted `TicketTask.pr_state` (dev-queue schema v8);
  attention-state decision table (ported `_summarize_status_checks`, rows
  5a-5c distinguishing BLOCKED-waiting-on-CI from genuinely approvable);
  `pr.merged` / `pr.ci_failed` / `pr.review_received` / `pr.mergeable` emitted
  on transitions diffed against persisted state (`pr.merged` also fires on
  first observation so late-enqueued tasks still retire). `retire_merged_prs`
  begins actually firing. `cw dev-queue tasks` gains `pr_state` (JSON) and an
  ATTENTION column (human); `status` gains per-client NEEDS_ATTN counts.
- **`cw result emit` — push-based completion** (#536 Phase 1, #977): workers
  push the full `AutoDevResult` through a strictly-validated CLI (reusing
  `cw result validate`, inheriting the A6 empty-ambiguity invariant); on
  success `session.last_result` is written synchronously under the sessions
  lock. The Stop hook remains the completion-event source but now defers to
  an emitted terminal result instead of overwriting it; the phantom-reconcile
  path gains the same gate so an emit-then-crash session is never re-salvaged
  over its authoritative result. Transcript sentinels are demoted to forensic
  fallback. `_seed_daemon_session` promoted to conftest for shared test use.

## [1.10.0] — 2026-07-04

**Observability sprint Wave 0**: worker-context correctness (the RFC 0007 W4
data-integrity floor), the per-lane circuit breaker, and defense-in-depth
against worker escapes onto the operator's main checkout.

### Added

- **Per-lane circuit breaker on consecutive spawn errors** (#875, #969): a
  lane that accumulates consecutive `spawn_error`s pauses instead of grinding
  a ticket to the attempt cap. Manual `cw lane resume` resets the
  consecutive-error counter (operator decision: resuming asserts the
  underlying problem is fixed). No auto-resume.
- **Main-checkout escape defenses** (#940, #972): new `cw guard-cwd`
  subcommand wired as a `PreToolUse` hook that blocks worker Bash calls whose
  cwd resolves to the client `workspace_path`; `resume_session` respawn guard
  (DAEMON-origin with no worktree hard-fails; USER worktree-purpose sessions
  get `check_not_main_checkout`); new `main_drift` reconcile sweep emitting
  `session.needs_attention` per tick while a live session's client checkout
  is dirty/ahead with the session homed elsewhere; freshness-gate divergence
  message now gives inspect-first advice instead of `pull --rebase`.
- **`cw event record session.needs_attention`** (#952, #965): the attention
  event type workers are instructed to emit on comments-fetch failure is now
  accepted by the record CLI.

### Fixed

- **Workers no longer plan against stale ticket context** (#952, #965): the
  plan stage live-fetches issue comments on every invocation (including
  re-dispatch rounds) and pins the resolutions-marker grep to that live fetch;
  intake's single-ticket fetch now requests comments explicitly. Root cause of
  the #949 three-round resolution-blindness incident; RFC 0007 W4's original
  suspect corrected in the RFC.
- **Empty ambiguity items can no longer park a ticket with nothing to answer**
  (#953, #966): strict model-layer rejection of question-less ambiguity items
  (the future `cw result emit` in-turn error), with the parse boundary
  filtering empty items and coercing all-empty arrays to a labeled synthetic
  placeholder that parks visibly. Contract invariant A6; no schema bump.
- **Event-follow staleness guard deduplicated and hardened** (#954, #971):
  `tail_events_follow` and `wait_for_event` share one offset-tracking guard;
  the unreachable size-decrease case logs and continues instead of silently
  misbehaving. Delivery contract unchanged.

## [1.9.1] — 2026-07-03

### Fixed

- **Deterministic `cw event tail --follow` test** (#948, #959): the flaky
  follow-mode test's fixed 2-iteration sleep budget is replaced with a
  poll-until-observed loop (spy on the streaming seam), tolerating the
  `tail_events_follow` st_size guard lag tracked as #954. Test-only change.

## [1.9.0] — 2026-07-03

The **reliability bug sprint, waves 2–3 (P0 correctness)**: every P0 from the
109-issue triage is now shipped. The pipeline can no longer emit a
false-positive review PROCEED for plan-contradicting work, silently bypass the
operator's scope gate, park still-working sessions without rescue, or lose an
approved plan between stages.

### Added

- **Late-sentinel rescue for parked sessions** (#918, #946): a terminal
  `AutoDevResult` recorded by the Stop hook on an already-parked task now
  rescues it through a shared routing helper that mirrors live
  `apply_staged_decision` semantics (including FINALIZE self-heal regress and
  terminal-stage `pr_url` preservation). Large-tier idle budget default
  raised to 3600s. `BlockedResult` arms stay RUNNING-gated — an operator park
  is never reversed by an unparseable late signal.
- **Non-deferrable review findings + `requeue --regress`** (#917, #955): a
  finding that the implementation contradicts the approved plan (or an
  operator mandate) cannot be adjudicated away — review exits `blocked` with
  `blocker.reason: "plan_deviation"`. Spec-citation claims ("required by
  spec") are cross-checked against `.cw/plan.md` verbatim. New optional
  `review.deferred` sentinel field surfaces deferral counts. New
  `cw dev-queue requeue --regress` permits a backward stage target on a
  blocked task — the operator's bounce-to-impl path.
- **`cw init --no-onboarding` runnability warning** (#922, #945): init now
  warns the client is not runnable until `--onboard-only`, and the Next-steps
  block points at onboarding first.

### Changed

- **Operator scope gate is escalate-only** (#926, #950): the gate fires when
  EITHER the operator's `--scope large` hint OR the worker's sentinel tier
  says large — a worker reclassifying to small can no longer bypass the
  operator's primary safety gate. Budget resolution unchanged.
- **Pre-flight Resolutions are binding plan constraints** (#828, #951): the
  plan stage extracts the single authoritative resolution set (body or
  comment marker), refuses multi-marker accretion, and emits a per-item
  `## Pre-flight Resolution Conformance` section the Plan Reviewer enforces.

### Fixed

- **Plan stage persists `.cw/plan.md`** (#943, #944): Stage 1 writes the
  reviewed plan to the worktree before posting/sentinel; Stage 2 falls back
  to the newest reviewed tracker comment before exiting `plan_missing`. The
  latent gap became fatal with instruction-literal worker models.

## [1.8.0] — 2026-07-02

The **reliability bug sprint, waves 0–1**: stabilized the CI gate, hardened
the review stage's sentinel contract, and closed a cluster of dispatch /
reconcile / doctor correctness gaps found by a full 109-issue triage. Also
lands the RFC 0005 F3 async LocalExecutor spawn.

### Added

- **Async `LocalExecutor.spawn()` + local-harvest crash recovery** (#888,
  #920): aider launches fire-and-forget via `Popen`; reconcile's local
  harvest completes the session when the process exits, including after a
  cw crash.
- **`cw spawn close --confirmed-dead`** (#928, #938): flag-distinguished
  close for provably-dead cross-session workers, so an auto-mode allow rule
  can authorize cleanup without weakening bare `spawn close`.
- **argv regression guard for `claude --bg` spawns** (#736, #933): asserts
  the prompt stays the trailing positional at both spawn chokepoints
  (`spawn_create_impl`, `resume_session`) — the #716/#731/#733 silent-idle
  regression class now fails tests instead of burning 30-minute sessions.
- **`wedge/active-no-daemon-entry` doctor class** (#925, #939): `doctor
  --reap` detects and clears ACTIVE/IDLE sessions whose daemon entry is gone
  (crash without sentinel), releasing the hook-context lock.

### Changed

- **Review-stage sentinel hardening** (#916, #932): `scope.tier` carries
  forward from the plan sentinel (no more small→large flip-flop loops) and a
  pre-exit dirty-tree invariant stops the review session exiting with
  uncommitted fix-loop work.
- **`_local_preflight` returns a discriminated union** (#919, #934):
  `_PreflightOK` NamedTuple replaces the tuple-with-dead-`or ""`-guards
  shape; callers narrow via `isinstance`.

### Fixed

- **Flaky `test_cli_event_tail_client_filter_comma_separated`** (#913,
  #931): hex-compatible session ids in negative assertions made the test
  order-dependent; the CI gate is deterministic again.
- **`session.completed` without a PR now emits `session.needs_attention`**
  (#923, #935): plan-stage parks are no longer invisible to operators.
- **Stale PENDING dedup** (#876, #937): reconcile parks (auto: cancels) a
  PENDING task whose ticket already has a globally-terminal sibling row —
  scoped strictly to `{COMPLETED, CANCELLED}` so multi-stage tickets and
  legitimate retries are never false-reaped.
- **Finalize double-fire** (#912, #941): doctor's BLOCKED_ON_USER collapse
  skips tasks that already carry a `pr_url`, killing the re-dispatch path
  that produced redundant empty PRs.

## [1.7.0] — 2026-06-30

The **local-model validation** sprint (RFC 0005 executors): the exit bar was
met — a debt-tier ticket (#889) walked `plan(claude) → impl(local/qwen) →
review(claude) → merged PR` on a lane pinned to the local backend. Alongside
the validation, this release hardens dispatch reliability (merge_pending,
review-gate harvest), adds a Codex review-only runner seam, tightens the aider
subprocess environment, and makes a silently dispatch-blocked client visible in
`cw status`.

### Added

- **Codex review-only runner seam** (#627, #904): `CodexRunResult` +
  `CodexRunner` + `FakeCodexRunner` — the foundation for a review-stage
  executor backed by the hosted Codex CLI, parallel to `LocalExecutor`.
- **`merge_pending` status** (#899, #901, #903): a PR-created-but-awaiting-CI
  run is coerced at the parse boundary (`status=blocked` + non-null `pr` →
  `merge_pending`) and routed to `BLOCKED_ON_USER` with its PR URL preserved,
  instead of being recorded `failed`.
- **Freshness-gate surfacing in `cw status`** (#908, #910): the headline
  `cw status` now shows a "Freshness gates (action required):" section listing
  each dispatch-blocked client with the reconcile hint, so a silently gated
  client is visible without parsing `cw dev-queue status`.

### Changed

- **Constructor-inject `StageExecutorConfig` into `ClaudeNativeExecutor`**
  (#887, #905): closes the E1 double-resolution — the executor receives its
  resolved config instead of re-resolving it.

### Fixed

- **Review-gate sentinel harvest** (#892, #907): `_parse_any_sentinel_from_transcript`
  now falls back to the surface_ref transcript when the csid transcript yields
  no sentinel, so a `review_pending_approval` emitted by a still-alive worker is
  harvested instead of being recorded `needs_salvage` (which had blocked
  `cw dev-queue approve`).
- **Pipeline model defaults + recommended-defaults docs** (#900).

### Security

- **aider subprocess environment allowlist** (#891, #906): `build_env()` now
  forwards only an allowlisted set of environment variables to the aider
  subprocess instead of the entire parent environment (which included secrets);
  adds an `aider_available()` seam.

### Documentation

- **Dispatch runbook — freshness-gate diagnosis** (#908, #909): §9.1 gains a
  symptom-first rule ("dispatcher up but nothing dispatching → check
  `skip_reason` before suspecting the monitor"), and §9.3b documents
  diverged-main caused by release/merge artifacts rather than a worker leak.

## [1.6.0] — 2026-06-29

The **executor infrastructure** sprint (RFC 0005): `cw` gains a pluggable
`Executor` abstraction so stages can run via aider + a local OpenAI-compatible
endpoint instead of Claude Code, with per-lane override support. Alongside it:
spawn-error exponential backoff, an in-process `cw dev-queue serve` supervisor,
prior-attempt context on retry, and a version-drift self-check exception.

### Added

- **LocalExecutor backend** (RFC 0005 F3, #866): aider-based executor that
  targets a local OpenAI-compatible endpoint, fully integrated with the
  per-stage resolution path.
- **Per-stage executor resolution + lane override** (E1, #874): each dispatch
  stage resolves its executor independently; lanes can pin a non-default
  executor via config.
- **`cw dev-queue serve`** (#871): in-process supervisor that runs the dispatch
  loop with configurable backoff restart on failure — replaces the bare
  `dispatch run` call for long-lived operator sessions.
- **`prior_attempts_summary` on retry** (#872): workers spawned for a retry
  receive a structured summary of all previous attempts, giving the model
  context on what was tried before.
- **`VersionDriftExit` exception** (#880): dispatch loop self-check raises a
  typed exception when it detects it is running a stale version, allowing the
  supervisor to restart cleanly.
- **spawn_error exponential backoff** (#879): failed spawn attempts back off
  with jitter before retry, preventing tight error loops on model/API outages.

### Changed

- **`merge_gate` blocker reason is now a static constant** (#881): removes the
  last inline string literal from the finalize path; finding is now
  grep-able across the codebase.
- **Subagent models pinned explicitly in `/auto-dev` pipeline** (#877, #220):
  each stage's spawned subagent declares its model tier rather than inheriting
  the operator's default, cutting unnecessary Opus fan-out.

## [1.5.0] — 2026-06-26

A **dispatch-hardening** release: a global attempt ceiling kills dead-requeue
churn, the finalize path gains a regress route for gate failures, and the
attention digest is scoped to live sessions only. Plus file-overlap merge gate
and several targeted fixes from the v1.4.0 stability wave.

### Added

- **Global attempt ceiling** (#850, #786): dispatch stops requeueing a ticket
  once it has hit the configured max-attempts threshold — prevents dead tasks
  from churning indefinitely.
- **finalize → IMPL regress path** (#858, #770): when a gate check fails during
  finalize, the task reverts to IMPL rather than wedging in an unrecoverable
  state.

### Changed

- **Attention digest scoped to live sessions** (#857): `orchestrate watch`
  attention column is now bounded to the recent window and live sessions only,
  eliminating noise from stale/completed sessions.
- **heartbeat + sentinel promoted to `SessionSummary`** (#845): moved from
  inline columns to the shared summary model so both `cw status` and
  `orchestrate watch` render them consistently.

### Fixed

- **File-overlap merge gate** (#849, #777): finalize now blocks on overlapping
  file edits between the worktree and main, with a null-safe blocker field for
  the `merge_gate_blocked` case.
- **cw-fanout blocked_on_user gate loop** (#860): the wave-monitoring loop now
  closes correctly when a task enters `blocked_on_user` — previously it could
  spin indefinitely.
- **gh_blocked disposition** (#846): the gh-blocked idle-park transition now
  passes its disposition through `transition_task_status` like all other
  terminal branches.

## [1.4.0] — 2026-06-23

The **live work dashboard** sprint: `cw orchestrate watch` gains the signals it
was missing, on top of a single audited status-transition seam (ADR-0010,
ADR-0011). Plus a dev-queue queue-view cleanup, the reaper's branch-absence
diagnostic (ADR-0009), and a fix to requeue context staleness.

### Added

- **Storm-deduped attention indicator** on `orchestrate watch` (#537): repeated
  `session.needs_attention` collapse into one actionable row per
  `(session, condition)` with an affected-session count — readable during a
  reconcile storm.
- **Heartbeat + sentinel columns** on the sessions table (#833):
  transcript-freshness age and the session's paused/sentinel status.
- **CI / mergeable column** on the monitored-PRs table (#834).
- **Terminal disposition column** on `cw dev-queue tasks` (#310): `shipped` /
  `no_op` / blocker reason per terminal row, via new `TicketTask.disposition` /
  `pr_url` / `completed_at` fields (dev-queue schema v4 → v5).
- **`transition_task_status` seam** (#835): the single authority for every
  `TicketTask` status change (ADR-0011).
- **Branch-absence diagnostic** on `SESSION_TIMED_OUT` (#808): a nullable
  `branch_state` annotation; never inferred as completion (ADR-0009).

### Changed

- **`cw dev-queue status` defaults to active-only** (#308): the TICKETS column
  shows PENDING/RUNNING/BLOCKED_ON_USER by default; `--all` restores the full
  list. Counts are unchanged.

### Fixed

- **Requeue context staleness** (#837): `requeue` reused the worktree's
  `.cw/context.json` materialized at first dispatch, so operator resolutions
  added between requeues never reached the worker. Intake now stamps
  `materialized_by_session` and re-fetches the ticket on a new session.
- **gh-blocked park disposition** (#842): the gh-blocked idle-park branch now
  stamps its disposition like its siblings, plus added stamping test coverage.

## [1.3.2] — 2026-06-20

A **hotfix** release closing the root cause of the dispatch worktree-leak
class of bugs (#766) that the v1.3.1 round only mitigated downstream.

### Fixed

- **GIT_* env leak into spawned workers** (#766, #790): `RealNativeDaemonClient`
  spawned `claude --bg` workers with no `env=`, so workers inherited the
  orchestrator's `GIT_DIR` / `GIT_WORK_TREE` / `GIT_INDEX_FILE`. Git honors
  those over `cwd`, redirecting every worker git operation to the
  orchestrator's `.git` / index — producing both a FILE leak (worker edits
  appearing uncommitted in the main checkout) and a COMMIT leak (worker
  commits landing on local `main`, diverging it from `origin` and wedging the
  dispatch loop's `--ff-only` auto-fast-forward). Workers now spawn with a
  GIT_*-stripped environment via a new `_spawn_clean_env()` helper.

### Documentation

- **#766 leak-recovery + #774 manual-finalize runbook procedures** (#788):
  added operator procedures to `docs/dispatch-runbook.md` for recovering from
  a leak and manually finalizing a stuck session.

## [1.3.1] — 2026-06-20

A **dispatch-reliability + observability/inspection CLI** release. This patch
round closes the remaining rough edges from the v1.3.0 reliability sprint and
ships the first wave of operator-facing inspection commands (`cw event
tail/wait`, `cw session show/list/wait/result`, `cw queue peek`) that make
it possible to observe a running dispatch loop without reaching into state
files by hand.

### Added

- **`cw event tail`** (#769): stream events from the history log; supports
  `--follow` for live streaming, `--since`, `--json`, and `init_cursor_at_end`
  for efficient tailing without replaying history.
- **`cw event wait`** (#275, #773): block until a matching event arrives,
  enabling scripted polling for CI integration and operator runbooks.
- **`cw session show / list / wait / result`** (#779): four inspection
  subcommands for a running or completed session — show full session detail,
  list all sessions with filter/sort, wait until a session reaches a terminal
  state, and print the final result sentinel.
- **`cw queue peek`** (#778): promote the ad-hoc `cw_queue_peek.py` script to
  a proper `cw queue peek` subcommand for inspecting the dispatch queue.
- **`LANE_CAP_BLOCKED` skip reason** (#588, #775): dispatch now records a
  dedicated `LANE_CAP_BLOCKED` skip reason when a lane is full but not
  otherwise blocked, giving operators a precise signal vs. the generic skip.
- **`SESSION_STAGE_TIMED_OUT_RETRIED` event** (#724, #785): reconcile emits
  this event before applying route policy on a genuine stage timeout, providing
  an auditable record of every retry decision.
- **`HeadNotOnDefaultBranchError`** (#761): new `WorktreeError` subclass for
  the "HEAD not on default branch" condition, enabling callers to handle it
  specifically without string-matching the exception message.
- **`is_documented_example` sentinel field** (#771): `auto_dev_result` parser
  rejects placeholder sentinels that set `is_documented_example: true`,
  preventing no-op completions from being accepted as real results.

### Fixed

- **Dirty-worktree push notification storm** (#763, #767): edge-trigger the
  dirty-worktree notification instead of level-triggering it — the notification
  is now emitted once on transition to dirty, not on every reconcile tick while
  the worktree stays dirty.
- **`dev_queue_lock` deadlock on `record_event`** (#765): `record_event` was
  called inside `dev_queue_lock` in `_collapse_blocked_on_user_tasks`, creating
  a potential deadlock when the event writer also acquires the lock; the call is
  now outside the lock.
- **Lane validation in `add_ticket`** (#760): `add_ticket` now validates the
  lane name and raises a clear error on unknown lanes, preventing silent ticket
  starvation when a caller supplies a misspelled lane.
- **World-state timeout check** (#315, #776): the session-timed-out check now
  consults the world state (last-seen timestamp) before declaring a timeout,
  reducing false positives for sessions that are alive but quiet.

### Chore / Docs

- Gitignore local artifacts: `.claude/worktrees/`, `scheduled_tasks.lock`,
  `prep-pr-state.json`, `docs/handoffs/` (#759).
- README and RFC/ADR status fields updated to reflect current reality (#755).

## [1.3.0] — 2026-06-18

A **pipeline-reliability hardening** release. The v1.2.0 staged engine was
dogfooded hard; this release fixes the silent-failure classes that surfaced —
each of which could waste a worker, lose completed work, or mislabel a ticket —
and adds `cw worktree gc` for squash-merge-aware worktree cleanup. Several of
these fixes were found and shipped by the staged pipeline dogfooding itself.

### Added

- **`cw worktree gc`** (#630): prune cw-managed worktrees whose branch PR is
  MERGED, determined via **PR state** (`gh pr list --state all`) rather than
  `git branch --merged` — which misses every squash-merged branch and let
  worktrees accumulate unbounded. Dry-run by default; `--apply` to act;
  `--include-closed` opt-in. Skips locked/bare worktrees and never force-removes
  a worktree with unsaved/unpushed work.

### Fixed

- **Stage-advance sentinels from exited workers were dropped** (#716): a staged
  worker emits `stage_complete` and exits, so the phantom path handled it with
  terminal-only salvage and never advanced the stage — every dispatch paid a
  ~21–26 min/stage wall-clock-timeout tax. The phantom path now routes the
  emitted advance sentinel through `apply_staged_decision`.
- **Tool-emitted sentinels were invisible to the transcript scan** (#731): a
  worker that emits the `AUTO_DEV_RESULT` block via a Bash `cat` lands it in a
  `tool_result` block, which neither `signal_stop` nor reconcile scanned (both
  read assistant-text only) → no routing → stall. Both paths now scan
  `tool_result` content.
- **`--disallowed-tools` swallowed the worker prompt** (#733): the variadic flag
  was passed as two tokens immediately before the positional prompt, consuming
  it — workers launched promptless and did nothing. Now passed as a single
  `--disallowed-tools=<pattern>` token.
- **A near-miss `stage_reached` failed the whole sentinel** (#748): an
  off-contract stage label (e.g. `stage4_pr_creation`) hard-failed validation
  and discarded completed work; it now coerces to the canonical stage by
  stage-number prefix (informational field), while genuine garbage still rejects.
- **An unknown-status sentinel was marked COMPLETED** (#750): an unparseable /
  unknown-status `BlockedResult` fell through to `COMPLETED`, silently retiring
  unshipped work as "shipped". It now routes to `FAILED` — terminal, but never
  false success.
- **Spawn flake went undetected for ~30 min** (#520): a `claude --bg` spawn that
  returned a short id but never registered in the daemon roster was marked
  RUNNING and only caught by the idle watchdog. Spawn now verifies roster
  registration and fails fast.
- **github-issues workers could stall on Linear OAuth** (#726): the Linear MCP
  is withheld (`--disallowed-tools`) from headless workers when the tracker is
  github-issues, so a Linear-flavored ticket can't trigger an unanswerable
  headless OAuth prompt.
- **`prep-pr` titled the PR from the trailing chore commit** (#722): on
  squash-merge this became a misleading permanent `main` subject. Title now uses
  tiered selection (first substantive commit / ticket title), skipping trailing
  lockfile/chore commits.
- **`dev-queue wait` rode to exit 124 on a mid-wait reap** (#542): a session
  reaped mid-wait (task → PENDING, `session_id` cleared) was indistinguishable
  from the spawn window and never surfaced; it now returns ATTENTION.
- **Branch-key merged check hardcoded `dev/`** (#728): the merged-PR check used a
  literal `dev/` prefix, breaking for any client with a custom
  `feature_branch_prefix`; it now resolves the prefix per-session from the SSOT.
- **Supervisor session continuity was never verified** (#519): reconcile now
  compares `Session.claude_session_id` against the supervisor's
  `resumeSessionId` and clears stale continuity on mismatch.

## [1.2.0] — 2026-06-16

The RFC 0005 **staged pipeline engine** goes live (milestone #8, Phase 1). The
forward-compat seams from v1.1.3 are now wired: `dispatch_tick` spawns one
session per stage (`/auto-dev-{plan,impl,review,finalize}`) and a stage-advance
machine drives the ticket PLAN→IMPL→REVIEW→FINALIZE→COMPLETED. Validated
end-to-end by dogfooding: the engine autonomously planned, implemented,
reviewed, shipped, and auto-merged a real ticket (#475 via PR #706).

### Added

- **Staged dispatch engine — RFC 0005 B2** (#617): `dispatch_tick` spawns
  per-stage via `ClaudeNativeExecutor` (no monolith prompt); `_stage_advance` +
  the scope-gated advance decision in `_apply_events_to_store`; `stage_base_ref`
  stamped at spawn and cleared on advance.
- **`stage_complete` sentinel status** (#699): a PR-less intermediate
  stage-success status so IMPL can advance to REVIEW. (PLAN/REVIEW advance via
  the scope-gated `*_pending_approval` statuses; IMPL previously had no valid
  success status and mis-emitted `shipped`, which the schema rejects without a
  PR.)
- **`cw dev-queue run --client/-c`** (#663): scope a dispatch tick to a single
  client's queue instead of ticking all clients.
- **Skill distribution on install** (#473 follow-on): `install.sh` now syncs
  `.claude/commands/` *and* `.claude/skills/` into `~/.claude/` on every
  install/upgrade, with a manifest-scoped prune that removes only paths cw
  itself installed — foreign skills are never touched. cw-coupled commands and
  skills that previously lived only in `~/.claude` (queue-issues, graduate-plan,
  review-sweep, setup, cw-session-watch) are migrated into this repo as the
  single source of truth.

### Fixed

- **Staged advance machine was unreachable in production** (#698): reconcile's
  emitted-sentinel router (`_apply_sentinel_to_task`) routed completed-stage
  tasks with the stale monolith mapping *before* the advance machine ran,
  blocking every staged ticket at PLAN. The advance decision is extracted into
  `apply_staged_decision` and shared by both the consume and reconcile paths.
- **Scope-gated advance ignored a null `scope.tier`** (#696): a real PLAN
  sentinel can emit `scope.tier=null` pre-impl; the advance machine now falls
  back to `task.scope_hint` (mirroring reconcile's tier resolution) instead of
  blocking small tickets.
- **Sentinel persisted after the advance decision** (#694): `last_result` is now
  written before the advance decision in `consume_completed_sessions` (forward-
  compat for stdout-carrying completion events).
- **Install served a stale cached wheel** (#473): `install.sh` now passes
  `--reinstall --no-cache`, so a code-changed/version-unchanged rebuild is never
  skipped.
- **Headless worker isolation guard** (#402): `auto-dev-impl.md` codifies that a
  headless worker's git operations target only its worktree
  (`cw-context.json:worktree_path`), never the operator's main checkout; the
  cw-side `worktree_path` injection landed earlier in `spawn.py`.

### Changed

- **`cli.py` split into a `cli/` package** (#705): the 3568-line module is broken
  into focused submodules; no behavior change.
- **Docs**: tracker-descriptor seam (ADR 0008), review-system-in-cw design
  (RFC 0006), and the stage ledger (#692).

## [1.1.3] — 2026-06-14

RFC 0005 forward-compat seams (milestone #7). Additive, dormant data-model and
executor scaffolding so a later staged-pipeline engine (v1.2.0) can be wired in
without another schema migration. No dispatch behavior change.

### Added

- **Stage data-model + schema bump** (#612): `Stage` enum, `StageExecutorConfig`,
  `StagePipelineConfig` (with a `LaneConfig.pipeline` lane override and
  `ClientConfig.pipeline`), and dormant `TicketTask.stage`/`stage_base_ref` +
  `Session.stage` fields. Bumps `CW_STATE_SCHEMA_VERSION` 9→10 and
  `DEV_QUEUE_SCHEMA_VERSION` 3→4 with store-level migrations that default the new
  fields on load (verified against real on-disk v9/v3 state).
- **`StageExecutor` seam** (#613): a `@runtime_checkable` Protocol plus
  `ClaudeNativeExecutor` wrapping `spawn_create_impl` + the native daemon
  (forwards `--model`). Unwired — not yet called by dispatch.
- **`cw schema stage-output <stage>`** (#614): exposes the per-stage sentinel JSON
  schema (the validation contract foreign executors will consume).
- **`.cw/` worktree exclude** (#615): worktree creation idempotently registers
  `.cw/` in `$GIT_COMMON_DIR/info/exclude`, never touching the consumer's
  committed `.gitignore`.

## [1.1.2] — 2026-06-14

Dispatch-reliability cluster — worker liveness, re-dispatch safety, and
disposition visibility (the 1.1.x reliability backlog; all share the
on-demand-reconcile staleness root captured in ADR-0007).

### Fixed

- **`claude_session_id` backfilled at spawn-return** (#635): `spawn_create_impl`
  now attempts `_csid_from_transcript` before `save_state`, so a live worker's
  session id is populated immediately instead of staying null until the next
  operator-triggered `reconcile()` (hours later). Makes liveness detection
  (csid→transcript→silence) actually work for fresh workers.
- **Shipped tickets are no longer re-dispatched** (#637): before reverting a
  RUNNING task to PENDING, reconcile consults world state — if the ticket's PR
  is merged, the task is marked completed instead of reverted+re-dispatched. The
  PR-merge pre-pass runs outside `sessions_lock` and the guard covers all three
  revert sites (`_act_on_phantom_candidates`, `_act_on_stalled_candidates`,
  `_act_on_idle_candidates`). Closes the data-safety hazard that re-ran an
  already-merged ticket under `reap_policy: auto`.
- **Approval-pending sessions are surfaced, not hidden** (#633):
  `plan_pending_approval` / `review_pending_approval` now map to
  `BLOCKED_ON_USER` (were silently recorded as `completed` with null
  disposition); `cw dev-queue status` gains a `BLOCKED` column.

### Docs

- **ADR-0007 — reconcile cadence and ownership** (#639): on-demand vs
  background-ticker vs daemon-primary-runner; recommends an opt-in periodic
  ticker (Option B2) with a cron fallback, daemon promotion deferred.
- **#636 known limitation** documented in `auto-dev.md` Step 4c: headless
  `gh pr create` is blocked by the `auto` permission classifier inside the
  worktree-isolated `/prep-pr` subagent; the effective fix (non-`auto` worker
  `permission_mode`) is deferred to the RFC 0005 FINALIZE/REVIEW stages
  (#621/#622), which carry the requirement.

## [1.1.1] — 2026-06-13

Dispatch/reconcile reliability and packaging-gate hardening (Sprint 0 follow-ons to RFC 0004 Phase 4).

### Added

- **CI `package-smoke` job** (#611): builds the wheel (`uv build`), installs it
  into a clean env (`uv tool install --no-cache`), and smoke-tests the installed
  `cw` — including `cw guide` to assert the `GUIDE.md` data file is packaged.
  Closes the gap where a packaging break (e.g. #609) passed CI and only failed
  at `uv tool install`.
- **`SESSION_REAP_AUTHORIZED` audit event** (#603): `_reap_session_by_selector`
  now emits `session.reap_authorized` after the destructive reap, recording
  authority (`operator` vs `orchestrate-run`), lane, and the proposed action —
  closing the auditability gap under the automated 4c consumer (ADR-0006).

### Changed

- **`cw dev-queue status` footer** (#598): the "Last dispatch tick per client"
  block is now labelled as a historical snapshot, not live state; added a
  "Reading the status output" section to the dispatch runbook.

### Fixed

- **Worktree fetch-fail log spam** (#597): an unreachable client `origin` no
  longer floods every dispatch tick with a multi-line git `fatal:` block —
  stderr is collapsed to one line and de-duplicated per client per run
  (caller-owned warn set, mirroring `warned_stale`).
- **Graceful `Ctrl-C` on `cw orchestrate run`** (#604): the poll loop now exits
  130 with a one-line "stopped" message instead of a raw `KeyboardInterrupt`
  traceback; cursor state stays clean (idempotent replay, no cursor flush).
- **Version single-sourced from package metadata**: `cw.__version__` is now
  derived via `importlib.metadata` instead of a hardcoded literal, so
  `cw --version` / `cw doctor` can never diverge from `pyproject.toml` again.
  (The first `v1.1.1` tag's release build correctly failed its version-match
  guard because the literal was missed — this removes that failure class.)

### Docs

- **RFC 0005 — staged pipeline & heterogeneous executors** (#629): the
  pipeline-axis design (stage as a first-class concept; `StageExecutor` seam).
  v1.1.x ships only the forward-compat seams; the engine lands in v1.2.0.

## [1.1.0] — 2026-06-12

Lane-aware dispatch, gated reaping, and state-integrity hardening.

### Added

- **RFC 0004 lane system — Phases 1–4** (#575/#576/#577/#581): First-class
  `lane` routing throughout the dispatch pipeline.
  - **Phase 1** (#575): `TicketTask.lane` field (default `"default"`);
    DEV_QUEUE_SCHEMA_VERSION v3.
  - **Phase 2** (#576): Two-tier lane-aware scheduler — per-lane concurrency
    caps, pause/resume, priority ordering.
  - **Phase 3** (#581): `cw lane` CLI (`create`, `pause`, `resume`, `list`,
    `show`, `set-concurrency`); `--lane` flag on `cw dev-queue add`; runtime
    concurrency overrides persisted in `ConcurrencyOverrides` outside
    `orchestrator.yaml`.
  - **Phase 4** (#577): Lane-aware `cw status` / dashboard grouping; consumer
    audit.
- **`SESSION_REAP_PROPOSED` event + gated-act authorization** (#573): reconciler
  emits `session.reap_proposed` before any destructive reap; the owning task is
  routed to `BLOCKED_ON_USER` under the default `signal_only` policy.
- **`ReapPolicy` enum** (#572): `signal_only` (default) keeps surfaces intact
  and waits for operator action; `auto` enables self-healing (stop daemon, revert
  task to PENDING, clean worktree).
- **Per-lane `reap_policy` resolution** (#582): each lane can override the
  client-level reap policy; the reconciler resolves the effective policy per
  session by checking lane → client → global in order.
- **Auto fast-forward local main** (#569): `cw dev-queue` fast-forwards the
  local main branch when it is behind origin before dispatching, preventing
  stale-base merges.
- **CI status + mergeable in `MonitoredPR`** (#571): `cw status` surfaces
  `ci_status` and `mergeable` for each open PR alongside the existing fields.
- **Agent onboarding wiring** (#562): `cw install` now registers the MCP server,
  adds the `cw` allowlist entry, wires the SessionStart hook, and appends the
  `CLAUDE.md` snippet in a single command.
- **Route emitted-but-unrouted sentinels** (#584): reconciler now routes
  `AUTO_DEV_RESULT` sentinels that were emitted before the idle watchdog fires,
  preventing orphaned successful results from blocking further dispatch.

### Fixed

- **dev-queue wait resolves oldest terminal duplicate** (#585): `cw dev-queue
  wait` now resolves the oldest terminal-state duplicate task rather than a live
  one, preventing premature wait-exit when duplicate entries exist.
- **Inbox cursor-not-found wedge + torn-read** (#565): event-history reader no
  longer wedges when the inbox cursor points past the end of a rotated file; torn
  reads under concurrent writers are also closed.
- **Config re-resolved each tick** (#566): `run_watcher_tick` re-reads
  `clients.yaml` on every dispatch tick so hot-edited config takes effect without
  restarting the watcher.

### Refactored

- **Migrate remaining `sessions.json` writers to `mutate_state()`** (#567): all
  state mutations now go through the single-lock path introduced in v0.14.2,
  closing the last direct-write windows.

### Schema

- **v8** (#573): added `Session.reap_proposed_at`. Purely additive; defaults to
  `None`. Auto-migrates on first load.
- **DEV_QUEUE v3** (#575): added `TicketTask.lane`. Purely additive; defaults to
  `"default"`. Auto-migrates on first load.

### Documentation

- **ADR-0006**: reaping is gated by an authority, not automatic.
- **State-integrity audit** (#38042be): ADR-0005, RFC 0004 §State integrity,
  implementation plans.
- **Headless post-sentinel hardening** (#580): salvage-ship recipe and
  turn-end hardening notes for headless sessions.

## [1.0.0] — 2026-06-11

First stable release: the multiplexer layer (cmux/tmux) is deleted entirely,
workers spawn via `claude --bg` and are tracked by the native daemon roster,
and the reap path has been bulletproofed end-to-end (#543).

### Architecture

- **Native supervisor replaces multiplexer layer** (#119/#521): cmux/tmux
  adapters, the `MultiplexerAdapter` abstraction, and all wrapper shims are
  deleted. Workers spawn via `claude --bg`; liveness tracked through
  `~/.claude/daemon/roster.json`. No external multiplexer required.

### Added

- **Observable reaps: `queue.session_reaped` + `ReapReason` taxonomy**
  (#380): the reconciler emits a structured `queue.session_reaped` event for
  every reap decision, carrying one of eight `ReapReason` values
  (`phantom_surface`, `idle_stall`, `usage_limit_cutoff`, `retry_cap_parked`,
  `wall_clock_budget`, `completed_backstop`, `salvage_completed`,
  `salvage_parked`). `Session.reap_reason` (schema v7) records the reason on
  the session object.
- **Confirm-before-reap** (#545): idle watchdog waits for
  `idle_confirm_observations` (default: 2) consecutive idle observations before
  triggering an idle-stall reap. `Session.idle_observation_count` (schema v6)
  tracks the accumulating count.
- **Widened subagent-liveness window** (#544): `SUBAGENT_LIVENESS_WINDOW_SECONDS`
  raised 900 s → 1800 s so a single long quiet tool call or in-flight subagent
  is not reaped as idle. The transcript-mtime window and elapsed budgets are
  unchanged, and roster presence is deliberately NOT treated as proof-of-life
  (a dead worker can linger in the roster).
- **Unified transcript locator via `surface_ref`-prefix glob** (#541): precise
  liveness check resolves the transcript path from the daemon session id prefix
  rather than scanning all transcripts.
- **Sentinel-aware `cw dev-queue wait`** (#535): `wait` detects
  `AUTO_DEV_RESULT` sentinels in the transcript directly, eliminating
  false-timeout (exit 124) for long-running workers whose reconcile cycle
  hasn't fired yet.
- **`cw result validate`** (#482): pre-emit gate validates a candidate
  `AutoDevResult` JSON object against the authoritative schema.
- **`cw schema`**: inspect Pydantic model schemas for `AutoDevResult`,
  `TicketTask`, and `Session` directly from the CLI.

### Schema

- **v5** (#119/#521): cleared legacy multiplexer `surface_ref` values on
  upgrade. Auto-migrates on first load.
- **v6** (#545): added `Session.idle_observation_count`. Purely additive;
  defaults to `0`.
- **v7** (#380): added `Session.reap_reason`. Purely additive; defaults to
  `None`.

### Documentation

- **Operator runbooks** (#538/#539): `docs/dispatch-runbook.md` (end-to-end
  `cw dev-queue` dispatch procedure) and `docs/session-disposition.md` (how to
  read a session's outcome from the transcript sentinel).
- **`docs/MIGRATION-0.x-to-1.0.md`**: updated to cover the v5→v7 schema
  chain, the new 1.0 contract surface, and the `cw daemon` deprecation shim.

### Known issues

- **#542**: `cw dev-queue wait` can ride to the hard timeout (exit 124) instead
  of returning exit 3 (ATTENTION) when a session is reaped mid-wait. The
  sentinel-aware path only catches successful sentinels; a reap-during-wait
  is not yet signalled early.

## [0.14.2] — 2026-06-03

Reliability-hardening release: a wave of concurrency, atomicity, and
crash-safety fixes across the state store, config writes, worktree lifecycle,
event history, and the reconcile/daemon loops — closing torn-read, TOCTOU, and
lost-update windows that surface under parallel dispatch.

### Fixed

- **`sessions.json` read-modify-write locking** (#424 → PR #437): the state
  file is now locked across the full read-modify-write, closing a lost-update
  window when concurrent session operations raced.
- **Atomic + locked `clients.yaml` write** (#429 → PR #442): config writes go
  through an atomic, locked replace so a crash or concurrent writer can't leave
  a truncated `clients.yaml`.
- **Atomic hook-context writes + live-session guard** (#427 → PR #440): spawn
  writes hook context atomically and refuses to overwrite a live session's
  context.
- **Event-history hardening** (#433 → PR #449): torn-read, TOCTOU, fsync, and
  poll-lock fixes in `history.py` and the channel servers.
- **Worktree dirty-state guards** (#425 → PR #439, #426 → PR #441): dirty-check
  before force-removing a stale/timed-out worktree, and refuse dirty-worktree
  reuse in `create_worktree`.
- **Interactive-start isolation guard** (#428 → PR #448): guard interactive
  `start` isolation and `fast_forward_main` so an interactive session can't
  clobber in-flight work.
- **Reconcile salvage + parked-session skip** (#431 → PR #446): reconcile
  salvages all terminal statuses and skips parked sessions instead of
  re-flagging them.
- **Malformed-roster tolerance + `idle_watchdog=0`** (#432 → PR #443):
  reconcile tolerates malformed roster JSON and honors `idle_watchdog=0` as
  "disabled".
- **Daemon tick guards** (#390 → PR #444): per-client and whole-tick guards in
  `run_watcher_tick` so one client's failure can't abort the tick.
- **Sparse sentinel coercion** (#430 → PR #445): legitimate-but-sparse
  `AutoDevResult` sentinels are coerced rather than rejected.
- **Dispatch stdout visibility** (#420 → PR #435): operator-visible stdout for
  `cw dev-queue run`.
- **Logging handler at entrypoint** (#423 → PR #434): the logging handler is
  configured once at the CLI entrypoint.
- **dispatch-guard workflow YAML** (PR #450): repair invalid YAML in the
  dispatch-guard workflow.

### Documentation

- **Full CI gate set documented** (#436 → PR #447): the quality-gate docs now
  cover format, `mypy --strict`, pre-commit, coverage thresholds, and
  diff-cover.
- **Two-branch model + stale comment** (PR #414): correct the two-branch model
  in `headless-contract.md` and a stale cmux comment in `worktree.py`.

### Operations

- **Dispatch-critical drift guard + release closer** (PR #415): CI guard for
  dispatch-critical drift, plus auto-close of `dispatch-drift` issues on
  release.

## [0.14.1] — 2026-05-30

Bug-fix release closing dispatch-reliability gaps surfaced by the 2026-05-30
fanout-cascade RCA: a re-dispatched ticket can no longer inherit a prior run's
worktree state, and the idle-watchdog budget is now operator-tunable so workers
mid-plan/review aren't reaped at 15 minutes.

### Fixed

- **Stale-worktree reuse** (#404 → PR #410): `create_worktree` verifies the
  existing worktree is checked out on the requested branch before reusing it,
  raising `StaleWorktreeError` on a mismatch (wrong branch, detached HEAD, or not
  a registered worktree). The dispatch loop catches it, force-removes the stale
  tree, and reverts the task to `PENDING` so the retry rebuilds clean — closing
  an infinite-respawn window. `reconcile` also reaps a timed-out session's
  worktree on both the wall-clock-timeout and idle-stall-recover paths.

### Added

- **Tunable idle-watchdog budget** (#412): new `idle_watchdog_seconds` key in
  `orchestrator.yaml` overrides the hardcoded 900s (15 min) global default —
  15 min was reaping headless workers still mid-plan/mid-review. Falls back to
  the constant when unset; per-ticket and per-tier overrides still take
  precedence. Also adds `.claude/project-config.yaml` pinning
  `tracking.primary.system: github-issues` for this repo.

## [0.14.0] — 2026-05-30

Dispatch-reliability release: the idle watchdog now **auto-recovers** stalled
headless workers (bounded retries, then parks) and **salvages** a terminal
sentinel before flagging, so a worker that already shipped is never mis-parked
as `blocked_on_user`. Plus deterministic sentinel routing, parse-boundary
coercions, a cross-client `cw queue list`, and watchdog/doctor robustness fixes.

### Added

- **Idle-stall auto-recovery** (#384 → PR #394): the idle watchdog now reverts a
  provably-idle headless worker to `PENDING` for re-dispatch (capped per tier via
  `idle_retry_cap_by_tier`), only parking it `BLOCKED_ON_USER` once retries are
  exhausted — instead of parking on the first stall.
- **Cross-client `cw queue list`** (#201 → PR #397): `cw queue list` with no
  CLIENT arg now shows tasks grouped across all configured clients.

### Fixed

- **Idle watchdog salvages terminal sentinels** (#398 → PR #400): a shipped/no_op
  session idle past the budget is salvaged to `COMPLETED` rather than flagged
  `BLOCKED_ON_USER`.
- **Deterministic parse-failure routing** (#263 → PR #396): `schema_version_unsupported`
  and other deterministic parse failures route to `FAILED` (not an infinite
  PENDING retry); unknown blocker reasons route to `COMPLETED`.
- **no_op pre-impl `scope.lines_actual` coercion** (#399 → PR #401): a `no_op` at
  `stage1_pre_flight`/`stage1_plan` with a stray non-null `lines_actual` is
  coerced clean at the parse boundary instead of failing `validation_failed`.
- **blocked + stray `next_actions` coercion** (#371 → PR #376).
- **Transcript-mtime liveness check** (#340 → PR #383): prevents false-positive
  watchdog fires on workers that are actively writing their transcript.
- **`cw doctor` wedge-detection robustness** (#354 → PRs #378/#379): BACKGROUNDED
  exclusion + subprocess timeouts.
- **Reviewer stale-ref helper** (#381 → PR #385): `fetch_feature_branch` resolves
  stale local refs before review.
- **`_accumulate_task_cost` docstring + is-None guard** (#352 → PR #377).

## [0.13.0] — 2026-05-29

Minor release hardening the dispatch-reliability path: terminal-sentinel
salvage before timeout/crash disposition, cleaner no_op contract parsing, and a
`cw doctor` worktree-path check — plus the dev-queue missing-dir guard and a
type-suppression cleanup batch.

### Added

- **`cw doctor` worktree path existence check** (#143 → PR #365): `cw doctor`
  now flags sessions whose recorded worktree path no longer exists on disk,
  catching the drift where a worktree is removed out from under a tracked
  session.

### Fixed

- **Sentinel salvage on timeout/crash** (#372 → PR #374): the `TIMED_OUT` and
  crashed-phantom sweeps in `reconcile` now recover a terminal-success
  `AUTO_DEV_RESULT` (`shipped`/`no_op`) from the session's transcript before
  finalizing disposition. A headless worker that emitted a valid sentinel and
  then stalled (e.g. waiting on CI) or whose surface died is now recorded
  COMPLETED with its real result — and its ticket is **not** reverted to
  PENDING — instead of being mislabeled `timed_out`/`crash` and re-dispatched
  (dup-PR risk). Guards the reused-worktree stale-transcript case (#358) by
  only trusting a transcript modified after the session started.
- **`no_op` + stray-PR coerced at parse boundary** (#367 → PR #370): a sentinel
  reporting `no_op` while also carrying a stray `pr_url` is now coerced to a
  clean `no_op` at the parse boundary, so the disposition isn't ambiguous
  downstream.
- **dev-queue `refresh-all` skips missing client dirs** (#356 → PR #369):
  `refresh-all` now gracefully skips clients whose workspace directory is
  missing (e.g. a dead `sigma` entry) instead of crashing the whole refresh.

### Removed / chore

- **`get_item` queue helper** (#360 → PR #368): adds a `get_item` accessor,
  dropping 7 `type: ignore[union-attr]` suppressions.
- **Test annotation fixes** (#361 → PR #373): removes 32 `type: ignore`
  suppressions across the test suite via proper annotations.

## [0.12.0] — 2026-05-29

Minor release covering the cw 1.0-march observability and orchestration
substrate: live work board, read-only session peek, atomic terminal
transitions, the queue-events MCP channel, cost tracking, and `cw doctor`
wedge detection. Also enables the native nightly soak clock toward 1.0.

### Added

- **`cw watch` live work board** (#126 → PR #347): full-screen TUI streaming
  cross-client session + queue state, refreshed from the event bus.
- **`cw peek`** (#122 → PR #346): read-only tail of a running session's output
  without attaching to or disturbing the surface.
- **`cw spawn complete`** (#121 → PR #344): atomic session terminal-state
  transition, closing the race between session-flip and queue-flip.
- **cw-queue-events MCP channel** (#125 → PR #355): pushes queue-state deltas
  with persist-on-emit + cursor replay, mirroring the PR-events channel. Track C
  complete (7/7).
- **`cost_usd` persistence, schema v4** (#124 → PR #351): per-session and
  per-ticket USD cost recorded on `Session` + `TicketTask`.
- **`cw doctor` wedge detection** (#123 → PR #353): drift checks for wedged
  sessions, `--reap` recipes, and `--json` output.
- **AUTO_DEV_RESULT schema Phase C+D** (#174 → PR #343): expanded contract for
  queue-orchestrator observability.

### Changed

- **CI: native nightly scheduled, cmux nightly de-scheduled** (PR #363):
  `nightly-native.yml` gains a daily 09:00 UTC `schedule:` trigger, starting the
  2-week native-soak clock toward 1.0 (gates #242/#119/#120). `nightly.yml`
  (cmux integration) is de-scheduled to `workflow_dispatch`-only ahead of cmux
  removal (#119).

### Fixed

- **Silently-idle watchdog → flag-only** (#348 → PR #349): the `silently_idle`
  watchdog no longer reaps the worker; it flags only and lets the run reach the
  60-min ceiling, avoiding false kills of active workers.
- **`cw_queue_peek` stale-transcript false STOP** (#358 → PR #359):
  `find_transcript_for_ticket` no longer picks the oldest stale transcript in a
  reused worktree (which produced bogus age + a false STOP recommendation).

### Removed / chore

- **Delete `pr_responder.py`** (#245 → PR #357): superseded by the event-driven
  review-monitor path.
- **Suppression audit** (PR #362): `noqa` / `type: ignore` count reduced 110 → 52.
- **Skill audit + `/cw-fanout`** (PR #350): cw skills re-aligned to current
  workflows; new `/cw-fanout` multi-ticket dispatch skill added.

## [0.11.2] — 2026-05-28

Patch release with two reliability fixes for the dev-queue dispatch path,
surfaced during the 2026-05-28 dogfood wave.

- **Code-fenced sentinel parsing** (#337 → PR #339): `parse_stdout` now
  tolerates AUTO_DEV_RESULT JSON wrapped in a Markdown code fence (```` ```json ````)
  when the explicit `<<<AUTO_DEV_RESULT ... AUTO_DEV_RESULT>>>` markers are
  absent. Previously the dispatcher treated such sessions as no-sentinel and
  spawned wasteful att2/att3 retries on already-shipped work. Closes #336
  (downstream consequence — silently_idle hangs after the parser returned None).
- **Watchdog default bump** (#340 stopgap → PR #341): `IDLE_WATCHDOG_SECONDS`
  raised from `300` → `900` (15 min), `idle_watchdog_by_tier['large']` from
  `600` → `1800`. The previous 300s budget false-positively flagged active
  small-tier workers (#337 itself took 14 min wall time and tripped the
  watchdog at 5 min). The deeper fix — transcript-mtime liveness detection
  — remains open under #340.

## [0.11.1] — 2026-05-27

Patch release covering #129's BLOCKED_ON_USER producer + watchdog and the
SHOULD_FIX follow-up batch from PR #323's review, plus the new
`cw-queue-peek` skill for in-flight session inspection.

- **`BLOCKED_ON_USER` producer + watchdog** (#129/#322 → PR #323):
  `QueueItemStatus.BLOCKED_ON_USER` + `OrchestratorEventType.SESSION_NEEDS_ATTENTION`
  enum additions; `signal_needs_attention` path in `wrapper.py` for paused-for-input
  sentinels; `flag_silently_idle_daemon_sessions` watchdog in `reconcile.py` for
  silently-stalled DAEMON sessions; `notify.py` peon-ping + `notify-send` push
  helper; `docs/headless-contract.md` updated with the BLOCKED_ON_USER section.
- **Watchdog hardening** (#324/#332): reorder writes — `save_state` (session →
  COMPLETED + `last_result`) fires before queue mutation; crash between
  session-flip and queue-flip recovers cleanly on next reconcile tick.
- **Per-ticket / per-tier IDLE_WATCHDOG_SECONDS override** (#326/#331): mirrors
  the `HEADLESS_TIMEOUT_SECONDS` override pattern from #265.
- **`notify.py` debug logging** (#327/#330): each fail-quiet exception path now
  logs at debug level so `CW_LOG_LEVEL=DEBUG` surfaces misconfigured peon.sh.
- **Test rigor** (#328/#333): `_is_paused_for_user_input` tests construct real
  `AutoDevResult` instances instead of `MagicMock`, so future schema changes
  fail loudly.
- **`cw-queue-peek` skill + script** (PR #335): in-flight inspection of
  RUNNING dev-queue sessions. Computes age, idle gap, last sentinel status,
  and PR state per session; recommends WAIT / PEEK / STOP via a 10-rule
  peek-stop ladder. Reports only — operator runs `cw spawn close <id>`
  after reviewing. Closes the gap between `cw-session-watch` (post-mortem
  exit status) and `cw-validate-result` (post-mortem sentinel inspection).

## [0.11.0] — 2026-05-27

Pre-1.0 substrate release covering multiplexer-removal Phase D, the PR
event channel architecture, orchestrator subagent + `cw orchestrator-start`,
dispatcher routing hardening, and freshness-gate guardrails.

Major themes since 0.10.0:

- **Multiplexer Phase D complete**: `MultiplexerAdapter` removed from
  `reconcile`, `dispatch`, `doctor`, `orchestrate`, and `cli`. Liveness
  checks switched to `claude agents --json` + `roster.json`. Net -252 lines
  across the substrate. (#167/#269)
- **PR event channel architecture**: new `cw_pr_events_server` MCP channel
  pushes review-monitor deltas with durable persist-on-emit and cursor
  replay (#138/#282, #139/#284, #114/#288). Daemon's pr-watcher loop
  retired in favor of event-driven routing (#299). Stdio MCP channel
  proxy added for capability declaration (#291). Channel server lazy-imports
  starlette so the module loads without the `[mcp]` extra (#306); 307
  redirect on bare `/sse` path fixed (#309).
- **Orchestrator subagent + `cw orchestrator-start`**: new `cw-orchestrator`
  subagent routes channel events (#115/#296/#301); new `cw orchestrator-start`
  CLI command spawns the orchestrator session (#295/#302). Frees the
  daemon from PR-response logic and centralizes routing.
- **Dispatcher routing hardening**: v4 statuses (`ambiguities_pending_resolution`,
  `premises_pending_verification`) now recognized as terminal at
  `schema_version=2` and route to BLOCKED (no more retry-on-paused-sentinel
  bug) (#316/#319, e538638). New `QueueItemStatus.CANCELLED` prevents the
  dispatcher race when `cw spawn close` runs against an in-flight tick
  (#317/#320). Short-form `stage_reached` aliases mapped to canonical
  values (#292/#293). Code-fence wrapped sentinels parsed correctly
  (#307). `dispatch_tick` guards against worktree == main checkout
  (#300/#311). Permission_mode uses explicit None check (#298).
- **Reconcile resilience**: 30s spawn grace window prevents same-tick
  phantom reaping (#271/#272). Short-id `surface_ref` matches against
  UUID-prefix `sessionId` (#273). Stale Stop hook dropped on worktree
  reuse for retry (#285/#287).
- **Freshness gate**: pre-dispatch `dispatch_tick` checks each client's
  local `main` against `origin/main`; stale clients emit
  `OrchestratorEventType.TICKET_NEEDS_SYNC` and skip the tick without
  burning a dispatch slot (#215/#268). Misconfigured clients no longer
  dump tracebacks (#278). New `cw dev-queue refresh-all` subcommand
  fast-forwards every configured client.
- **Headless config**: default `HEADLESS_TIMEOUT_SECONDS` bumped 30→60
  minutes (#266). Per-ticket / per-`scope.tier` override (#265/#279)
  allows large-scope work room to finish.
- **CI scaffolding**: nightly integration workflow at
  `.github/workflows/nightly-integration.yml` exercises real `claude --bg`
  / `claude agents --json` / `claude stop` via `pytest -m integration`;
  `workflow_dispatch`-only until API budget is allocated (#110/#318).
  `[mcp]` extra installed in CI so pr-events tests + coverage run
  (#283).
- **Cleanup**: legacy `handoff.py` deleted (#246/#277); transcript handoff
  is now covered by `claude --resume`.

Full per-PR detail in the GitHub release notes (auto-generated by
`release.yml`).

## [0.10.0] — 2026-05-25

Pre-1.0 substrate release covering native-daemon dispatch hardening,
sentinel-capture observability, queue retry-cap, AUTO_DEV_RESULT
schema v4, and ruff/lint discipline.

Major themes since 0.9.0:

- **Native-daemon path**: `cw start` / `cw resume` migrated to
  `claude --bg + attach`; origin-aware Stop hook; settings.local.json
  write hardened.
- **Sentinel observability**: headless DAEMON sessions now persist
  `last_result` via `signal_stop` parsing (#225/#226); contract-level
  Blocker carries explicit retry policy (#193); `/cw-validate-result`
  and `/cw-followup` skills surface sentinel-aware post-run actions.
- **Queue resilience**: dedupe + remove + clear + reconcile-sweep
  (#177/#221); validation_failed retry-cap + sentinel-to-task routing
  in `signal_stop` (#251/#261); reconcile sweeps stalled headless
  sessions to TIMED_OUT (#185/#260).
- **AUTO_DEV_RESULT v4**: `ambiguities_pending_resolution` and
  `premises_pending_verification` promoted to canonical statuses
  with closed `next_actions` vocabulary (#191/#262).
- **Pipeline guardrails**: `_validate_worktree` pre-flight gate (#186);
  ANSI-strip on `claude --bg` stdout parsing (#203/#204); `cw doctor`
  setup checks (#142/#219); diff-cover pre-push hook (#250).
- **Cost guardrails**: per-client `worker_model` field pins spawned
  workers to Sonnet by default (#248/#254).
- **Ruff hardening**: rule selection expanded across exception
  handling, logging, pathlib, async, and defensive bundles (#230 family
  → #240, #241, #252, #253, #256, #258). Diff-cover gate mirrored
  locally via pre-push hook (#250).

Full per-PR detail in the GitHub release notes (auto-generated by
`release.yml`).

## [0.8.3] — 2026-05-21

Patch release — closes the wedged-`RUNNING` loop called out as a known
issue in 0.8.2. Dispatched `/auto-dev` workers that exit cleanly now
produce a `SESSION_COMPLETED` event with `crashed: false`, so the queue
task transitions `RUNNING → COMPLETED` instead of sitting on a consumed
concurrency slot.

### Fixed
- **Clean-completion signal for dispatched workers** (#99, #101).
  - `cw.spawn` now routes daemon spawns through
    `cw run-claude -- --print '<prompt>'` (instead of raw
    `claude --print`), passing `CW_CLIENT` / `CW_PURPOSE` /
    `CW_SESSION_ID` env so the wrapper can target the specific session
    even when concurrent daemon sessions share `(client, purpose=impl)`.
  - `cw.wrapper` detects headless mode (`--print` in args), tees
    claude's stdout to fd 1 while capturing the last 1 MiB into a
    bounded buffer, parses for the `<<<AUTO_DEV_RESULT…>>>` sentinel
    on clean exit, and emits `SESSION_COMPLETED` via the new
    `signal_completed()`. Idempotent against reconcile racing ahead.
    Falls back to `signal_idle` on parse failure or non-zero exit so
    reconcile's phantom-pane path still catches real crashes.
  - `CompletionReason.NORMAL` added for the wrapper-signaled terminal
    path (distinct from `CRASHED` written by reconcile).
- 0.8.2's consume-side `crashed: true` skip remains intact — no
  regression on the genuinely-crashed path.

### Known issues
- Full per-status routing (`shipped` / `no_op` → COMPLETED,
  `blocked` / `plan_pending_approval` → PAUSED_NEEDS_HUMAN) is still
  scoped to #58. This release ships the terminal-vs-respawn distinction
  only; all non-crashed completions currently land as COMPLETED.
- #59 resume-detection on re-invoke depends on `last_result` being
  populated, which this release enables — but the dispatch-side
  resume-injection is separate work.

## [0.8.2] — 2026-05-06

Patch release — fixes a queue-accounting bug discovered while validating
0.8.1 end-to-end. With 0.8.1's producer fix in place, `SESSION_COMPLETED`
events now carry `ticket_id` — but `consume_completed_sessions` was
matching on `ticket_id` alone, so a `crashed: true` event from a prior
(reconcile-reverted) session could falsely COMPLETE a freshly-respawned
task for the same ticket.

### Fixed
- **`consume_completed_sessions` now skips `crashed: true` events** and
  matches non-crashed events on `session_id` when both sides have one
  (#97, #98). Reconcile is the authoritative path for crashed sessions
  (RUNNING → PENDING revert); the consumer no longer shadows that with a
  spurious COMPLETED transition. Stale events from older sessions for
  the same `ticket_id` are rejected via `session_id` disagreement.
  - `TicketTask` gains a nullable `session_id` field stamped by
    `dispatch_tick` after spawn returns and cleared by `reconcile` on
    revert. Legacy tasks/events without the field fall back to
    `ticket_id`-only matching for backward compatibility.

### Known issues
- Reconcile still has no clean-completion signal — workers that exit
  successfully (`/auto-dev` returns to a bash prompt inside the tmux
  pane) sit `RUNNING` indefinitely, and tmux-session kills are still
  observed as `crashed: true` (now correctly skipped, but the queue
  task ping-pongs RUNNING ↔ PENDING via dispatch respawn). Tracked in
  #99 — not blocking this release; #98's fix prevents the false
  COMPLETED transitions that previously masked the issue.

## [0.8.1] — 2026-05-04

Patch release — fixes a queue-accounting bug introduced in 0.8.0 that
caused every `cw dev-queue` task to stay `RUNNING` forever.

### Fixed
- **`session.completed` events now carry `ticket_id`** (#94, #95). The
  reconciler emitted `SESSION_COMPLETED` without the `ticket_id` field,
  so `consume_completed_sessions` skipped every event and dev-queue
  tasks never transitioned to `COMPLETED`. Concurrency-cap accounting
  treated stranded `RUNNING` tasks as live, progressively starving
  available slots until the queue would refuse to dispatch anything new.
  - **Producer side:** the reconciler now includes `ticket_id` in the
    emitted payload whenever the session name parses as auto-dev,
    mirroring what `session.spawned` already does.
  - **Consumer side:** `consume_completed_sessions` falls back to
    parsing `ticket_id` from `session_name` when the payload lacks it.
    Drains historical `RUNNING` tasks whose completion events predate
    the producer-side fix — no manual queue-file surgery needed.
- `ticket_id_for_session` is now public (renamed from
  `_ticket_id_for_session`) so dispatch and reconcile share the parsing
  helper rather than duplicating the prefix logic.

## [0.8.0] — 2026-05-04

First release of the **0.8.0 milestone** — substrate for autonomous
`/auto-dev` dispatch via `cw`. This release ships parent/worker session
linkage, the headless contract parser, the structured `AutoDevResult`
sentinel, and the dispatch path that wires it all together.

Skipping 0.7.0 — the work landed under a 0.8.0 milestone tag (cw#52–#55
substrate, cw#56–#59 dispatch arc) and a single-digit-up bump matches
the surface-area change.

### Added
- **Spawn API + bidirectional parent-child persistence** (#53, #65). New
  `cw.spawn` module owns session creation; parent and worker sessions
  reference each other via `parent_session_id` / `worker_session_ids`
  fields on `Session`. Replaces the ad-hoc state writes in `start_session`.
- **State schema v2** (#62). `Session` gains linkage fields. Migration
  is automatic on read; old states are upgraded in place.
- **Doctor linkage drift detection** (#55, #68). `cw doctor` reports
  stale `worker_session_ids`, mismatched `parent_session_id`, and
  asymmetric references as failed checks contributing to the exit code.
  Each `linkage/*` check carries a remediation hint. `cw doctor --reap`
  additionally reconciles phantom sessions via the surface liveness
  check.
- **Dispatch headless mode** (#78). `dispatch_tick` spawns daemon
  workers with `--headless` and threads `parent_session_id` through so
  the worker's `AutoDevResult` lands on the parent.
- **AutoDevResult sentinel parser** (#57, #80). `cw.auto_dev_result`
  parses the `<<<AUTO_DEV_RESULT … AUTO_DEV_RESULT>>>` block emitted by
  headless `/auto-dev`, validates §3-§5 invariants, and persists the
  result on the worker `Session`. Six failure modes return synthetic
  `BlockedResult` rather than raising.
- **AutoDevResult `schema_version: 2`** (#82). Adds the `no_op` status
  (skill detected the ticket already satisfied; no plan, no branch, no
  PR) and `close_issue_as_completed` advisory `next_actions` value.
  v1-tagged payloads with v2-only statuses are rejected as
  `validation_failed`. Parser accepts both v1 and v2 during the rollout
  window.
- **Headless `/auto-dev` contract spec** (#60, #69). New
  `docs/headless-contract.md` documents the producer/consumer surface
  the skill emits and `cw` consumes. Source of truth for cross-repo
  drift checks.
- **Project `/ship-it` command** (#61). `.claude/commands/ship-it.md`
  used by the auto-dev pipeline's `/prep-pr` integration.

### Changed
- **CI hardening**:
  - `mypy --strict` enforced project-wide (#73).
  - 88% baseline coverage gate (#73).
  - 90% **patch** coverage enforced via `diff-cover` on PRs (#79).
  - Nightly cmux smoke run scaffolded (#73), launching cmux via the
    macOS `.app` bundle (#74).
- **Worktree slug charset** (#84). `slugify_branch` now matches
  `claude -w`'s validator (`[A-Za-z0-9._-]+`) instead of just collapsing
  path separators. Unblocks GitHub-issue ticket ids like `#7` from
  `cw dev-queue` dispatch.

### Fixed
- **`start_session` parent edge cases** (#64, #72). Idempotent on
  re-spawn; rejects parent IDs that don't exist; rejects self-parent.
- **`start_session` dual `save_state`** (#63, #70). Single atomic
  write — earlier flow wrote twice and could leave linkage half-applied
  on crash.
- **Dead `WorkerEntry.missing` field** (#66). Removed; tests tightened.

### Removed
- `WorkerEntry.missing` (#66) — never read by any consumer.

## [0.6.4] — 2026-05-01

Completes the dispatch-spawn fix started in 0.6.3. The earlier release
addressed the surface-level `claude -w` validator error, but two
deeper problems still made `cw dev-queue run` non-functional end-to-end:

1. `dispatch_tick` only ran `worktree_path.mkdir(...)` — it never
   created a real git worktree. Claude would have started in a plain
   (non-repo) directory.
2. The dispatch / pr_responder / plan call sites all wrote a prompt to
   a temporary file and immediately read it back into the spawn
   command string — pointless file roundtripping that obscured the
   real call.

### Fixed
- `cw.dispatch.dispatch_tick` now calls `create_worktree(client, branch)`
  (idempotent — returns the existing path if already created) instead
  of `mkdir`-ing an empty directory. `cw.pr_responder` uses the same
  pattern for PR-event branches.
- `cw.worktree._run_git` strips `GIT_*` from the subprocess env so
  cw's git operations always target the client repo at *cwd*. Without
  this, running cw from inside a git hook (e.g. a pre-commit pytest
  run that exercises dispatch) would leak `GIT_DIR` / `GIT_INDEX_FILE`
  and produce confusing "Not a directory" errors.

### Changed
- `cw.spawn.spawn_create_impl` and `cw.pr_responder._spawn_session`
  now take a `prompt: str` rather than a `prompt_file: Path`. Callers
  inline the prompt directly. The `cw spawn` CLI reads the file at the
  user-facing boundary and passes the contents through.
- `cw.plan` still persists the planner prompt to disk for audit /
  debugging but no longer reads it back to inline into the spawn.
- `tests/conftest.py::make_git_repo` now initialises with an empty
  `main` commit (and a per-repo `user.email` / `user.name`) so callers
  that exercise `git worktree add` have something to branch from.

## [0.6.3] — 2026-04-19

Surface-level fix for a `cw dev-queue run` regression: dispatch was
running `claude -w <absolute-worktree-path>`, but `claude -w` takes a
worktree *name*. The absolute path's leading `/` made the first segment
empty and failed claude's name validator, so no DAEMON session ever
started. This release dropped the `-w` flag and `cd`s into the
worktree path. (See 0.6.4 for the rest of the fix — the path itself
was still just an empty directory rather than a real git worktree.)

### Fixed
- `cw.spawn.spawn_create_impl` and `cw.pr_responder._spawn_session`
  no longer pass `-w` to claude.

## [0.6.2] — 2026-04-19

Phantom-session reconciliation. When tmux dies (machine sleep/restart)
or cmux surfaces close, `sessions.json` used to drift from reality —
dead sessions stayed ACTIVE/IDLE, blocking new dispatch and lying in
`cw status`. This release adds multiplexer/state reconciliation with
a transient-outage safety guard so a short cmux/tmux hiccup cannot
mass-reap live sessions.

### Added
- Multiplexer/state reconciliation. Phantom sessions (tmux/cmux surfaces
  that no longer exist) are detected and reaped automatically on `cw status`,
  `cw list`, `cw start`, and at the top of each `dispatch_tick`. Explicit
  reconciliation is available via `cw doctor --reap`.
- `MultiplexerAdapter.list_surfaces()` on the adapter protocol; implemented
  for tmux, cmux (macOS), and fake backends.
- Public `dev_queue_lock` context manager in `cw.dev_queue` for callers
  that need load → mutate → save around the queue.

### Changed
- `start_session`'s "Launching ... surfaces" message now names the active
  backend (tmux/cmux/fake).
- Dev-queue `TicketTask`s associated with reaped DAEMON sessions revert
  from RUNNING to PENDING so the dispatch loop retries them.
- `RealCmuxAdapter._call` now normalises socket `OSError` and
  `json.JSONDecodeError` into `CwError`, giving callers a single
  exception type to guard against backend failures.
- `reconcile()` refuses to mass-reap when the adapter reports zero live
  surfaces but the persisted state still has ACTIVE/IDLE sessions with
  surface refs — a transient cmux/tmux outage no longer marks every
  session COMPLETED/CRASHED. `compute_drift` stays pure; the guard
  lives only in the side-effecting path.
- `RealCmuxAdapter.list_surfaces` returns an empty set on any enumeration
  failure (including per-workspace `surface.list` errors) rather than a
  partial set, matching the all-or-nothing protocol contract expected by
  the reconciler.
- `ReconcileReport` carries `phantom_session_names` alongside IDs so
  callers no longer need to reload state to resolve names.
- `dispatch_tick` guards the reconcile call and logs failures instead
  of halting the dispatch loop on a reconcile error.
- `doctor._check_reconcile` narrowed its `except Exception` to
  `except CwError` and wraps the reconcile call itself so that an
  unexpected failure is reported as a check result rather than
  crashing `cw doctor --reap`.

## [0.6.1] — 2026-04-19

Small correctness fixes for state durability on Linux and worktree path
sizing for cmux.

### Fixed
- `fix(state)`: all JSON state files (sessions, dev queue, plan, cursors)
  now write via atomic rename so a crash mid-write cannot leave a
  truncated file behind (#46 / #48).
- `fix(worktree)`: the default worktree path now stays under cmux's
  64-character workspace-name cap, avoiding spawn failures when branch
  names push the computed path over that limit (#47 / #49).

## [0.6.0] — 2026-04-18

The multi-platform bridge. `cw` now runs natively on Linux via tmux,
while keeping the macOS-native cmux path unchanged. Backend choice is
driven by a three-tier selector so CI, power users, and single-user
preferences all have a way in.

### Added
- `cw.tmux.TmuxAdapter`: a tmux backend that wraps the `tmux` CLI via
  `subprocess`. A workspace maps to a tmux session, a surface to a
  pane. Raises `CwError` at instantiation time if `tmux` is not on
  PATH (#38).
- Three-tier backend selector in `cw.cmux.get_backend_adapter()`:
  `CW_BACKEND` env var → `orchestrator.yaml` `backend:` field →
  platform default (`darwin` → cmux, everything else → tmux). Setting
  `CW_BACKEND=fake` returns a `FakeCmuxAdapter` for CI and local
  smoke tests (#37).
- `BackendName` enum in `cw.models`; optional `backend` field on
  `OrchestratorConfig`.
- `MultiplexerAdapter` protocol — the backend-neutral name the
  protocol carries going forward. `CmuxAdapter` is a type alias kept
  for one release (#36).
- `cw doctor` subcommand and module — reports resolved backend,
  binary/daemon availability, config and state file validity, and
  version. Exits non-zero when any check fails (#41).
- Parametrized protocol-conformance suite covering every adapter
  class (`tests/test_adapter_protocol.py`) (#39).
- `integration` pytest marker for end-to-end tests that shell out to
  a real multiplexer.

### Changed
- CI matrix is now `[ubuntu-latest, macos-latest]`; tmux is installed
  via apt/brew on the matching runner, and the tmux integration test
  runs on both OSes (#40). Release workflow mirrors the matrix.

### Migration notes
- `from cw.cmux import CmuxAdapter, get_cmux_adapter` keeps working
  in this release. Switch to `MultiplexerAdapter` and
  `get_backend_adapter` before 0.7.
- On Linux, `cw` now defaults to tmux — install `tmux` or set
  `CW_BACKEND=cmux` (if you really want the macOS-only cmux path).

## [0.5.0] — 2026-04-18

Foundations for the multi-platform bridge landing in 0.6.0. No new user
features in this release — the focus is de-risking the tmux backend by
paying down debt in state isolation, error handling, schema migration,
and docs.

### Added
- `schema_version` field on `CwState` and `DevQueueStore`, with a
  `migrate_cw_state` pass that handles field renames and coerces unknown
  `SessionOrigin` values to `user` with a warning instead of crashing
  (#31).
- Accessor functions in `cw.config` (`state_dir()`, `events_dir()`,
  `queues_dir()`, …) so path-consuming modules read the current value at
  call time rather than caching the import-time global (#29).
- `tests/test_exceptions.py` exercising the exception hierarchy, and a
  regression test locking in the Linux-safe retirement path (#34).

### Fixed
- `cw orchestrate retire` no longer crashes on Linux when no session is
  correlated to the merged PR — adapter resolution is deferred until a
  surface actually needs to be closed (#30).
- Test runs no longer leak state into `~/.local/share/cw` or
  `~/.config/cw`. The autouse `tmp_config_dir` fixture covers every
  consumer via the new accessors (#29).

### Changed
- Documentation no longer references the retired Zellij multiplexer.
  README, CLAUDE.md, install guides, and in-source docstrings now speak
  of the pluggable multiplexer backend (cmux today; tmux in 0.6.0) (#32).

### Removed
- `ZellijError` (unused) and the `zellij-plugin/` Rust/WASM scaffold
  (#33). The `zellij_pane → surface_ref` migration in `load_state` is
  preserved as migration armor for older state files on disk.
