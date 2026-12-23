# claude-workspace (`cw`)

Multi-session workspace orchestrator for Claude Code. `cw` lets you drive parallel autonomous Claude workers across your repos — enqueue tickets, dispatch workers, monitor progress, and handle gates — while staying the coordinator rather than the implementer. The coordinator is the long-lived orchestrator Claude session by default; a human is escalated to only for genuine product/scope forks and gates they explicitly opted into ([ADR-0020](docs/adr/0020-the-operator-is-the-orchestrator-session.md)).

The core loop: **harden a ticket → dispatch it → workers implement, review, and ship → the orchestrator triages gates and cleans up.**

## Prerequisites

- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) — AI coding assistant (required)
- [uv](https://docs.astral.sh/uv/) — Python package manager (required)

## Installation

```bash
# Install from GitHub
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"

# Pin to a specific release (see github.com/mattwwarren/claude-workspace/tags for the latest)
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG:?Set CW_TAG to a release tag that includes cw skills install}"

# Install from local clone (development)
git clone https://github.com/mattwwarren/claude-workspace.git
cd claude-workspace
uv tool install --editable ".[mcp]"
```

`uv tool install` installs the CLI only. Then run `cw skills install`: it copies the skills, commands, subagents and helper scripts packaged in that release into `~/.claude/` (no clone needed; see [docs/INSTALL.md](docs/INSTALL.md#release-path-cw-skills-install)). From a clone, `./scripts/install-skills.sh` links them into the checkout instead.

> **Stale binary warning:** `uv tool install --force` caches by version string. After pulling new code,
> use `--reinstall --no-cache` and verify with a subcommand `--help`, not `cw --version`.

## Getting Started

```bash
# Register a project
cw init my-project --path /path/to/repo

# Orient: verify queue and health
cw dev-queue status
cw doctor

# Harden a ticket (sweep for ambiguities before dispatch)
# In a Claude Code session: /harden-ticket PROJ-123

# Dispatch
cw dev-queue add PROJ-123 --client my-project --scope large
cw dev-queue run --once

# Monitor
cw board                                    # inspect the work board
cw dev-queue wait PROJ-123 -c my-project   # block until terminal (6h ceiling), JSON exit codes

# Clean up after terminal
cw spawn close <session-id>
cw dev-queue remove PROJ-123 -c my-project --all
```

## The Daily Workflow

Terms used below (ticket vs. task, session vs. worker, park, gate, sentinel,
disposition vs. `blocked_reason`, the two attempt counters) are defined in one
place: the **Vocabulary** section of `cw guide`.

### Sprint recipe (operator perspective)

The "operator" is whoever is operating cw — by default the long-lived
orchestrator Claude session (`/orchestrate-sprint`, `/cw-fanout`,
`/cw-followup`), not a human at a keyboard (ADR-0020). Every step below is run
by that session; a human is escalated to only for genuine product/scope forks
and for gates they explicitly opted into (`signoff: operator`, finalize hold, `scope_hint: large`).

1. **Orient** — `cw dev-queue status` (expect empty/known), `cw doctor` (expect healthy)
2. **Scope** — take the epic; split into sub-tickets if large; note sequential deps
3. **Harden** — run `/harden-ticket` on each ticket to resolve technical ambiguities upfront
4. **Dispatch** — `cw dev-queue add <id> -c <client> -s large` → `cw dev-queue run --once`
5. **Watch** — `cw dev-queue wait`; monitor for transcript silence >25 min
6. **Triage gates** — adjudicate `plan_pending_approval`, `ambiguities_pending_resolution`, `review_pending_approval`, `blocked` as they surface
7. **Verify** — read the worker's sentinel (`cw session result`), run the gate, check the PR
8. **Clean up** — `cw spawn close` → `cw dev-queue remove`

### Information flow

```
Orchestrator session (coordinator)
    │
    ├─ /harden-ticket <id>          ← pre-flight: resolve ambiguities before dispatch
    │
    ├─ cw dev-queue add <id>        ← enqueue
    │
    ├─ cw dev-queue run [--once]    ← dispatch: spawns claude --bg worker per ticket
    │         │
    │         ▼
    │   Worker runs /auto-dev --headless
    │         │
    │         ├── Stage 1: Plan     → posts plan to Linear / GitHub Issue
    │         ├── Stage 2: Impl     → pushes branch to origin
    │         ├── Stage 3: Review   → runs reviewers, fix loop
    │         ├── Stage 4: PR       → opens PR, arms auto-merge where permitted
    │         └── emits AUTO_DEV_RESULT sentinel (JSON)
    │                 │
    │                 ▼
    │   reconcile() reads sentinel → updates queue task status
    │
    ├─ cw dev-queue wait ← monitor terminal status
    │
    └─ triage gates, clean up
```

### Gate handling (by sentinel status)

| Status | Action |
|---|---|
| `shipped` | Done. PR is live, with auto-merge armed only where the repository permits it. |
| `no_op` | Ticket already satisfied. The orchestrator closes it as completed with a citation. |
| `stage_complete` | Staged pipeline: one stage (HARDEN/PLAN/IMPL/REVIEW) finished cleanly — not terminal. `cw` auto-advances the ticket to the next stage. |
| `merge_pending` | PR created but CI/merge gate hasn't cleared yet. Not a failure — don't re-dispatch, just monitor the PR. |
| `ambiguities_pending_resolution` | The orchestrator answers the questions on the issue from the ticket's sources of truth (a genuine product/scope fork goes to the human, batched into one question), then re-dispatches. |
| `premises_pending_verification` | The orchestrator verifies the flagged premises on the issue, then re-dispatches. |
| `plan_pending_approval` | Usually released automatically by the `auto_adopt_clean_plan` gate recipe (on by default) unless it touches a forbidden area or carries `scope_hint: large`. If it stays parked on a forbidden area, the orchestrator reads the plan comment, then runs `cw dev-queue approve` (records the approval on the row for any tracker; `--post-marker` also posts an audit-only `<!-- auto-dev-plan-approved: <sha> -->` on GitHub, binding it to the approved draft's fingerprint — nothing reads it back as approval evidence). A `scope_hint: large` park is the operator's own "gate this ticket" flag: the orchestrator notifies the human instead of approving it. |
| `review_pending_approval` | Usually released automatically by the `auto_approve_clean_review` gate recipe (on by default) unless health is degraded, a forbidden area is touched, or it carries `scope_hint: large`. If it stays parked on degraded health or a forbidden area, the orchestrator reviews the diff against the ticket's sources of truth, then either approves (`cw dev-queue approve`) or ships directly (`gh pr create` + `prep_pr_finalize.py arm-automerge`). Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. A `scope_hint: large` park is the operator's own "gate this ticket" flag: the orchestrator notifies the human instead of approving or shipping it. |
| `merge_gate_blocked` | A prior pipeline PR is still open. The orchestrator merges or closes it, then re-dispatches. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. |
| `scope_exceeded` | Diff grew past the declared scope tier. The orchestrator re-scopes the ticket or approves it. |
| `forbidden_area` | Change touches a forbidden path (see client config). The orchestrator triages it; only a genuine product/scope fork goes to a human. |
| `empty_diff_blocked` | The branch has no commits ahead of the default branch at IMPL/REVIEW exit. The orchestrator checks what the worker did, then requeues, or closes the ticket only once its acceptance criteria are verified satisfied (cite the merged PR/commit) or it is verified duplicate/obsolete (cite the superseding ticket). |
| `stale_dispatch` | The ticket already has an open, unmerged PR from an earlier dispatch. The orchestrator merges or closes that PR, then requeues. Arm only with `prep_pr_finalize.py arm-automerge`, never `gh pr merge --auto`. Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do not decide from the `.claude/project-config.yaml` in your current directory. |
| `blocked` | The orchestrator triages `blocker.reason` and `blocker.retry_eligible`, and re-dispatches if eligible. The row copies `blocker.reason` into its `blocked_reason` (the `cw dev-queue tasks` REASON column). |

Use the `/cw-session-watch` skill to read a session's exit status without hand-grepping events and transcripts, and `/cw-followup` to act on the sentinel automatically (close `no_op`, rebase+PR for `merge_gate_blocked`, draft a Decisions section for ambiguities/premises, escalate real blockers).

## CLI Reference

### Session inspection

| Command | Description |
|---------|-------------|
| `cw list` | List all sessions across clients (read-only; never reconciles) |
| `cw status` | Show session health dashboard (read-only; never reconciles) |
| `cw guide` | Print the operator guide (`cw/data/GUIDE.md`) |
| `cw skills install [--force]` | Copy the skills, commands, agents and scripts packaged in this release into `~/.claude` |

Pure reads safe for external pollers (`cw list`, `cw status`, `cw session show|list|result|wait`, `cw dev-queue status --json|tasks|show`, `cw orchestrate status`, `cw board --once`) are listed with their caveats in `cw guide` under "Pure reads".

### Dispatch queue

| Command | Description |
|---------|-------------|
| `cw dev-queue add <ticket> -c <client> [--stage <s>]` | Enqueue one or more tickets for dispatch (optionally at a given stage) |
| `cw dev-queue run [--once]` | Dispatch pending tasks (up to concurrency cap) |
| `cw dev-queue serve [--supervised]` | Run the dispatch loop with automatic restart on crash; `--supervised` also restarts it onto newly installed code when the checkout moves |
| `cw dev-queue status` | Show queue state and last tick summary |
| `cw dev-queue usage-limit clear -c <client> [--dry-run] [--force]` | Lift a client's usage-limit back-off window early after a manual account reset (probes the account first unless `--force`) |
| `cw dev-queue tasks` | List dev-queue tasks with typed field output |
| `cw dev-queue adopted-prs -c <client>` | Read-only: `<number> <branch>` per live adopted row (finalize Step 4a inventory, #2949) |
| `cw dev-queue show <ticket> [-c <client>] [--json]` | One ticket's full row (blocker details, attempts vs ceiling, session liveness, PR, skip reason, approvals) and the legal next commands |
| `cw dev-queue wait <ticket>... [--any]` | Block until terminal (6 h default, `--timeout 0` = no limit); several tickets with `--any`; structured JSON exit codes |
| `cw dev-queue approve <ticket>` | Approve a plan/review gate, or clear an operator-signoff hold |
| `cw dev-queue requeue <ticket>` | Requeue a `BLOCKED_ON_USER` ticket back to pending |
| `cw dev-queue recover-red-pr <ticket> -c <client>` | Recover a shipped (COMPLETED) PR whose required check failed: disarm auto-merge, regress to impl with head-pinned CI-failure feedback (#2905) |
| `cw dev-queue recover-plan-scope-drift <ticket> -c <client> --action replan\|retry-original-plan --expected-head <sha> --expected-park <token>` | Recover an adopted PR parked `plan_scope_drift` without granting any file: replan under an operator signature hold, or re-run impl once its recorded external blocker merged (#4042) |
| `cw dev-queue drain --held -c <client>` | Resume every held (Rule-5 availability-park) ticket back to PENDING at its own stage |
| `cw dev-queue unblock <ticket>` | Clear salvage/park markers and requeue a `SALVAGE_PARKED` ticket |
| `cw dev-queue move <ticket> --to <lane>` | Re-lane a ticket |
| `cw dev-queue cancel <ticket>` | Cancel a pending ticket and stop any running session |
| `cw dev-queue remove <ticket> --all` | Remove a ticket from the queue |
| `cw dev-queue clear -c <client> [-s <status>] --confirm` | Delete tasks for a client (previews by default; add `--confirm` to delete). With no `-s`, RUNNING/BLOCKED_ON_USER/AWAITING_OPERATOR_SIGNOFF are excluded unless named explicitly |
| `cw dev-queue plan` | Spawn `/orchestrate-plan` to produce a DispatchPlan |
| `cw dev-queue refresh-all` | Fast-forward all client repos to origin/main |
| `cw queue peek` | In-flight inspection of RUNNING dev-queue sessions (age, idle gap, sentinel, PR state) |

`cw dev-queue wait` exit codes: `0`=shipped/no_op · `1`=failed/cancelled · `2`=blocked/pending-triage · `3`=attention (stale transcript, or a mid-wait reap confirmed by `reap_proposed_at`) · `4`=human gate (operator signoff, finalize hold, `scope_hint: large`) · `5`=stuck (a PENDING blocker that will not clear on its own, or an unrouted plan/review approval result) · `124`=timeout. Dispatch's own hand-offs (fix loop, unrouted approval results on a RUNNING row) keep waiting

For a wave of tickets, the `/cw-fanout` skill wraps this whole table — pre-flight, enqueue, dispatch, and monitor — into one orchestrated motion, using the `/cw-queue-peek` skill's WAIT/PEEK/STOP ladder to decide whether to keep a long-running session alive.

**Operator signoff gate** (RFC 0007 Phase 3): configure `--signoff operator` on `cw dev-queue add`, a lane, or the global default to force a ship checkpoint a ticket can't clear on its own — a gate the human explicitly opts into, so clearing it stays theirs (ADR-0020). A gated ticket parks as `AWAITING_OPERATOR_SIGNOFF` at the REVIEW→FINALIZE boundary; `cw dev-queue approve` clears it forward (large-tier tickets need it twice — once for the ordinary review gate, once for signoff), and `cw dev-queue requeue --stage <earlier> --regress` sends it backward instead.

**Proactive finalize hold** (RFC 0011 A3): configure `--hold-finalize` on `cw dev-queue add`, `finalize_gate: manual` on a lane or a client, or `default_finalize_gate: manual` globally to stop a ticket before an *unattended* finalize. A held ticket parks as `BLOCKED_ON_USER` with disposition `finalize_gate_held` at the REVIEW→FINALIZE boundary, wins outright over the signoff gate when both are armed, and is released only by an operator-initiated `cw dev-queue approve` (a gate the human opted into, so releasing it stays theirs) — an automatic gate-recipe approve declines and emits `gate.auto_approve_held` instead. `cw dev-queue drain` deliberately does not batch-release it.

### Orchestrator

| Command | Description |
|---------|-------------|
| `cw orchestrate status [--limit N] [--since <event-id>] [--pr-limit N \| --all-prs]` | Snapshot of orchestrator pipeline state; last 20 events and up to 50 monitored PRs by default, `--since` reads only events after an id |
| `cw orchestrate watch [-c <client>] [--all-lanes] [--ticket <id>]` | Persistent, silent attention stream for the Monitor tool: one line per event that needs you (with its next command), `STUCK` lines for PENDING tickets that will not clear on their own; first line is the resolved scope (live dashboard: `cw board`) |
| `cw orchestrate workers` | List active worker sessions |
| `cw orchestrate run --lane <name>` | Run the reap-authority loop for a lane |
| `cw orchestrate start --lane <name>` | Bind lane reap authority |

### Spawn (low-level worker management)

| Command | Description |
|---------|-------------|
| `cw spawn -c <client>` | Spawn a daemon worker directly |
| `cw spawn close <session-id>` | Stop a live daemon worker |
| `cw spawn complete <session-id>` | Mark a worker session complete with result |

### Lanes

| Command | Description |
|---------|-------------|
| `cw lane ls -c <client>` | List lanes for a client |
| `cw lane add <name> -c <client>` | Add a dispatch lane to a client |
| `cw lane pause <name> -c <client>` | Pause a lane (stop new dispatch into it) |
| `cw lane resume <name> -c <client>` | Resume a paused lane |
| `cw lane rm <name> -c <client>` | Remove a lane from a client |
| `cw lane set <name> max_parallel=N -c <client>` | Set a lane's `max_parallel` / `attempt_ceiling` (refused inside a dispatch worker; audited as `lane.config_changed`) |

### Sprint buildout

| Command | Description |
|---------|-------------|
| `cw sprint plan <rfc-path> --out <file>` | Parse an RFC into a reviewable buildout plan |
| `cw sprint apply <plan-file>` | Idempotently apply the plan: milestone, epics, tickets |

The `/sprint-buildout` skill wraps this pair end-to-end — presenting the one approval gate, running an adjacent-bug pull-in scan, and (config-gated) mirroring pages to Notion.

### Maintenance

| Command | Description |
|---------|-------------|
| `cw init <name> --path <path>` | Register a new project |
| `cw doctor [--reap]` | Health check; `--reap` repairs common wedge conditions; `--reap --ticket <T> -c <C>` repairs only that (client, ticket) |
| `cw upgrade-workers` | Restart all daemon-managed background sessions on the latest model |
| `cw board` | Lane × stage pipeline cockpit (`--once` for a static/CI-friendly snapshot) |
| `cw schema` | Inspect Pydantic model schemas (`AutoDevResult`, etc.) |
| `cw session show/list/result/wait` | Inspect session state without going through `cw list`/`cw status` (pure read) |
| `cw peek <session>` | Emit the last N lines of a worker's transcript output |

### Worktree management

| Command | Description |
|---------|-------------|
| `cw worktree gc` | Prune worktrees for squash-merged or closed branches (checks PR state) |
| `cw worktree setup -c <client>` | Run the client's `worktree_setup` commands once in the current linked worktree (for isolation reviewers); JSON plus exit 0 (ready or not configured) / 1 (failed) / 3 (refused); `--status` prints the last recorded outcome and runs nothing |
| `cw worktree merge-probe --base <b>` | Would merging `origin/<b>` into HEAD conflict? JSON plus exit 0 (no merge needed) / 1 (conflict) / 3 (unknown); read-only, never fetches |
| `cw worktree changelog-sync --base <b>` | After a release cut, merge `origin/<b>` into HEAD and re-home the branch's CHANGELOG bullets under `[Unreleased]`; JSON plus exit 0 (clean or moved) / 1 (conflict, or refused for a rebuild refusal, a branch that already contains `origin/<b>`, an in-progress merge or a dirty tree: read `state`) / 3 (unavailable); never fetches |
| `cw worktree changelog-sync --base <b> --union-conflict` | Opt-in, non-default base only: when GitHub reports an epic-child PR `DIRTY` because both sides added CHANGELOG bullets while the local probe is clean, make one plain `git merge --no-ff` of `origin/<b>`; same JSON keys and exit codes as above, and `disposition` is `default_branch_base` when refused because `<b>` is the default branch; never fetches |

### Other

| Command | Description |
|---------|-------------|
| `cw config show` / `cw config concurrency` | Show configuration / manage concurrency overrides (`set ceiling=N -c <client>` sets one client's dispatch ceiling) |
| `cw preflight <ticket> -c <client>` | Pre-flight checks for one ticket before dispatch (one JSON object; exit 1 on a hard failure) |
| `cw body-sha <ticket> -c <client>` / `cw body-sha --body-file <path>` | Print a ticket body's `body_sha` (the value `cw dev-queue approve` recomputes; `-` reads stdin; exit 1 when no body can be read) |
| `cw post-comment <ticket> --body-file <path>` | Redact an agent-authored body (paths, secret shapes), wrap and split it, post it to the GitHub issue and read every part back; one JSON result (exit 0 posted, 1 refused with nothing public, 3 partial with a comment possibly public). `--emit-only --out-dir <dir>` writes the parts for Linear instead |
| `cw completion <shell>` | Print shell completion snippet |
| `cw resolve-installed <candidate>...` | Print the first candidate that is a non-empty regular file, polling up to 10 s on a miss (used by the Step 2.5 gate-key fences; exit 1 with per-candidate state on stderr) |
| `cw result validate -` / `cw result emit` | Validate, or record onto a session, an AUTO_DEV_RESULT sentinel |
| `cw event record/tail/wait/prune` | Record, read, block-until, or prune events on the orchestrator bus |
| `cw review register <pr-url>` | Register a PR you were asked to review as a watched PR |
| `cw pr-channel` / `cw queue-channel` / `cw operator-channel` | MCP notification servers — wired into a session's `.mcp.json` to push PR/queue/operator events into Claude Code |

`cw pr-channel proxy --client-id <client>` forwards only PR events for the
repo that client resolves to, and fails closed (forwards nothing, logging the
failed step) if the repo cannot be resolved; pass `--all-repos` for an
intentionally unfiltered stream. See
[`docs/operator-channel.md`](docs/operator-channel.md#cw-pr-channel-proxy-repo-scoping-2146). The PR channel's message contract and coverage matrix are in [`docs/pr-channel.md`](docs/pr-channel.md).

## Slash Commands (Claude Code Skills)

These are invoked inside a Claude Code session and form the daily operational toolkit.

### Core pipeline

| Command | When to use |
|---------|-------------|
| `/auto-dev <ticket-id>` | Full automated pipeline: intake → plan → impl → review → PR. Main driver for individual tickets in interactive mode. |
| `/guided-issue <ticket-id>` | The same five phases by hand: it stops for your go before anything leaves the machine, changes host setup or needs your decision, and needs no dispatcher. Use it for a first run. After a complete run it offers once to automate stages for that client. It has not yet been exercised live. |
| `/auto-dev --headless` | Same pipeline, no interactive prompts. This is what `cw dev-queue run` dispatches workers to run. |
| `/harden-ticket <id>` | Pre-flight sweep: resolves technical ambiguities, escalates product forks, posts **Pre-flight Resolutions** comment. Run before every non-trivial dispatch. |

### Planning and queuing

| Command | When to use |
|---------|-------------|
| `/auto-dev-plan` | Stage 1 only: draft plan, run spec + soundness reviewers, post to issue tracker. |
| `/queue-issues` | Select open tickets from the tracker and enqueue them for parallel dispatch via `cw dev-queue`. |
| `/auto-debt <ticket-id>` | Constrained auto-dev for small-scope tech debt tickets. |
| `/sprint-buildout` | Turn a hardened RFC into a filed GitHub sprint block — milestone, epics, tickets, an adjacent-bug pull-in scan, and (config-gated) Notion mirror pages. Wraps `cw sprint plan`/`apply`. |

### Dispatch monitoring and follow-up (skills)

Once tickets are enqueued, this is the toolkit for watching a wave and closing it out without hand-rolling queue inspection every time:

| Skill | When to use |
|-------|-------------|
| `/cw-fanout` | Enqueue a batch of tickets and drive the whole wave to terminal in one motion — pre-flight, dispatch, monitor via the queue-peek ladder, close gate tickets inline. |
| `/cw-queue-peek` | In-flight check on RUNNING sessions — age, idle gap, sentinel status, PR state — recommends WAIT / PEEK / STOP. |
| `/cw-session-watch` | Reliably determine whether a dispatched session has ended and what its exit status was, without grepping events/transcripts by hand. |
| `/cw-followup` | React to a finished session's sentinel: close `no_op`, rebase + open PR for `merge_gate_blocked`, draft a Decisions section for ambiguities/premises, or escalate a real blocker. |
| `/cw-validate-result` | Forensic read on a completed run: extract the `AUTO_DEV_RESULT` sentinel and validate it against the headless contract. |
| `/cw-smoke-test` | End-to-end dogfood of the `/auto-dev --headless` pipeline against one ticket — pre-flight through sentinel validation, PASS/FAIL. |

### Review and shipping

| Command | When to use |
|---------|-------------|
| `/review` | Run the review suite on the current branch. |
| `/review-sweep` | Sweep all open PRs for feedback and CI status. |
| `/review-monitor` | Watch a PR and respond to review events. |
| `/address-review` | Address review comments on a GitHub PR and post replies. |
| `/prep-pr` | Prepare a PR: format title/body, wire auto-merge, post to tracker. |
| `/ship-it` | Final gate check + merge. **Project-scoped** — each repo supplies its own, as a command (`.claude/commands/ship-it.md`) or a skill (`.claude/skills/ship-it/SKILL.md`, `.agents/skills/ship-it/SKILL.md`); `/prep-pr` Step 8 probes all three and blocks if none is present. Never installed globally. |
| `/post-review` | Post-merge cleanup and debt filing. |

### Session management

| Command | When to use |
|---------|-------------|
| `/handoff` | Generate a handoff document for resume or context transfer. |
| `/setup` | Onboard a new project into `cw` (config, hooks, MCP servers). |
| `/install-cw` | Install `cw` and configure Claude Code integration on a fresh machine. |

### Orchestration (advanced)

| Command | When to use |
|---------|-------------|
| `/orchestrate-phase` | Run a single pipeline phase in an orchestrated multi-session setup. |
| `/graduate-plan` | Route an approved plan to the right implementation track. |

## The `/auto-dev` Pipeline

`/auto-dev` is the core automated pipeline. In headless mode (what `cw` dispatches), it runs without interactive prompts and emits a structured `AUTO_DEV_RESULT` sentinel at the end.

```
Stage 0: Intake          ← fetch ticket, resolve tracker, origin sync check
Stage 1: Plan            ← draft or validate plan, ambiguity scan, spec+soundness review
Stage 2: Implement       ← spawn impl agent in worktree, push branch
Stage 3: Review          ← spawn review agents, adjudicate findings, fix loop (≤5 cycles)
Stage 4: PR Creation     ← merge gate check, create PR, arm auto-merge where permitted
Stage 5: CI Wait         ← skipped headless (orchestrator concern)
```

**Scope tiers** control approval automation:
- **Small** (no forbidden-area touch, at any size): most gates auto-skip. Size is advisory only: a plan or diff over 10 files or 500 lines is `large_diff`, which selects the Opus impl model and the full reviewer set but never parks a gate
- **Large** (touches a forbidden area — migrations or auth/security core): plan and review park at an approval gate. The `auto_adopt_clean_plan` / `auto_approve_clean_review` gate recipes still release any park whose sentinel reports `forbidden_touched: false` (a pre-v4 size-only Large); a gate they decline for a forbidden area touched or degraded health is adjudicated by the orchestrator session, which escalates to a human only for a genuine product/scope fork; an explicit `scope_hint: large` is the operator's own opted-in human gate, so the orchestrator notifies the human rather than clearing it

**Sentinel output** (headless only):

```json
<<<AUTO_DEV_RESULT
{
  "schema_version": 4,
  "ticket_id": "PROJ-123",
  "status": "shipped",
  "stage_reached": "stage5_post_create",
  "scope": {"tier": "small", "files": 3, "lines_estimate": 40, "lines_actual": 47, "forbidden_touched": false},
  "plan_source": "github_issue_existing",
  "branch": "dev/proj-123-fix-login",
  "pr": {"number": 42, "url": "https://github.com/org/repo/pull/42", "base": "main", "auto_merge": true},
  "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, "recommendation": "PROCEED"},
  "blocker": null,
  "next_actions": ["wait_for_ci"]
}
AUTO_DEV_RESULT>>>
```

This is the minimum payload that actually passes `cw result validate -` — `scope.lines_estimate`, `scope.forbidden_touched`, `plan_source`, `pr.base`, and `health` are all required once `stage_reached` is past `stage1_plan`/`stage1_pre_flight`, and a `shipped` status requires `"wait_for_ci"` in `next_actions`.

`cw` parses this sentinel via `reconcile()` to route tasks to terminal queue states. See [`docs/headless-contract.md`](docs/headless-contract.md) for the full schema.

## Configuration

Config lives at `~/.config/cw/clients.yaml`.

```yaml
clients:
  my-project:
    workspace_path: /path/to/repo
    default_branch: main
    worker_model: claude-sonnet-5-5   # pin model for autonomous workers
    worker_effort: high               # --effort for autonomous workers (inherit = no flag)
    lanes:
      - name: default
        max_parallel: 2
        reap_policy: signal_only      # signal_only (default) or auto
```

Key fields:

| Field | Description |
|-------|-------------|
| `workspace_path` | Absolute path to the project repo (or use `repo_path` + `branch` for worktree mode) |
| `worker_model` | Model for workers (`claude --bg`). |
| `worker_effort` | Effort for workers (`--effort`): `low`, `medium`, `high`, `xhigh`, `max`, or `inherit` (no flag). Default `medium` on `claude-opus-5-5` pins only. |
| `lanes` | Named dispatch lanes with `max_parallel`, `reap_policy`, and `priority` |

See [config/CONFIG_REFERENCE.md](config/CONFIG_REFERENCE.md) for all options and worktree-mode configuration.

## Architecture

- **Daemon workers** — `cw` spawns workers via `claude --bg`, tracked by short hex session ID in `~/.claude/daemon/roster.json`. No multiplexer required.
- **Reconcile** — `cw doctor --reap` and each dispatch tick call `reconcile()` to detect phantom sessions (in state but absent from the daemon roster). Default `reap_policy: signal_only` emits `SESSION_REAP_PROPOSED` and routes to `BLOCKED_ON_USER` without destructive mutation. `reap_policy: auto` or `cw doctor --reap` performs actual cleanup. `cw list`/`cw status` never reconcile.
- **Sentinel parsing** — the `/auto-dev --headless` worker emits a structured `AUTO_DEV_RESULT` JSON block at session end. `reconcile()` reads this from the transcript to advance the queue task.
- **File-based locking** — prevents concurrent state corruption from parallel session operations.
- **Event bus** — `~/.local/share/cw/events/inbox.jsonl` provides an audit trail; MCP servers (`cw pr-channel`, `cw queue-channel`, `cw operator-channel`) push filtered events to Claude Code sessions.
- **Worktrees** — impl agents work in isolated git worktrees; `cw worktree gc` prunes merged ones.

### Key files

| Path | Purpose |
|------|---------|
| `~/.config/cw/clients.yaml` | Client configuration |
| `~/.local/share/cw/sessions.json` | Session state |
| `~/.local/share/cw/dev_queue.json` | Dispatch queue |
| `~/.local/share/cw/events/inbox.jsonl` | Event history |
| `~/.claude-workspace/orchestrator.yaml` | Dispatch-loop tuning (created with defaults on first run) |
| `~/.claude/daemon/roster.json` | Native daemon session roster |

### Architecture decisions

See [`docs/adr/`](docs/adr/) for formal ADRs. Key decisions:

- **On-demand reconciliation** — no background daemon; `reconcile()` runs from `cw doctor --reap` and each dispatch tick. `cw status`/`cw list` are pure reads.
- **Durable signals as state** — pipeline state lives in Linear comments, git commit trailers, and GitHub PR fields. No `.auto-dev-state.json` files. Resume detection is pure derivation from these durable signals.
- **Fact gates advancement** — orchestrator completion gates (diff non-empty, tests pass, branch pushed) are deterministic; agent self-assessment is advisory only.

## Shell Completion

```bash
# Bash (~/.bashrc)
eval "$(_CW_COMPLETE=bash_source cw)"

# Zsh (~/.zshrc)
eval "$(_CW_COMPLETE=zsh_source cw)"

# Fish (~/.config/fish/config.fish)
_CW_COMPLETE=fish_source cw | source
```

## Further Reading

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — codified system principles and anti-patterns (§7/§8), source of truth for plan-time soundness review
- [`cw guide`](src/cw/data/GUIDE.md) — operator how-to, always matches your installed version
- [`docs/INSTALL.md`](docs/INSTALL.md) — detailed install and upgrade instructions
- [`docs/dispatch-runbook.md`](docs/dispatch-runbook.md) — end-to-end `cw dev-queue` dispatch procedure
- [`docs/session-disposition.md`](docs/session-disposition.md) — reading a session's outcome from transcript sentinels
- [`docs/headless-contract.md`](docs/headless-contract.md) — `AUTO_DEV_RESULT` schema and event taxonomy
- [`docs/events.md`](docs/events.md) — event bus reference
- [`docs/operator-channel.md`](docs/operator-channel.md) — operator MCP notification channel reference
- [`config/CONFIG_REFERENCE.md`](config/CONFIG_REFERENCE.md) — full configuration reference

## License

This is free and unencumbered software released into the public domain. See [UNLICENSE](LICENSE).
