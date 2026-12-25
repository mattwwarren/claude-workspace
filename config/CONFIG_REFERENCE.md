# cw Configuration Reference

Complete reference for `cw` client configuration.

## Prerequisites

- **[Claude Code](https://docs.anthropic.com/en/docs/claude-code)** - AI coding assistant (required)
- **[uv](https://docs.astral.sh/uv/)** - Python package manager (for installation)

No terminal multiplexer is required — cw 1.0 removed the tmux/cmux backend and
spawns workers directly via `claude --bg` (see
[docs/MIGRATION-0.x-to-1.0.md](../docs/MIGRATION-0.x-to-1.0.md)).

## Quick Start

```bash
# Install
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"

# Add your first project
cw init my-project --path /path/to/repo

# Check the queue
cw dev-queue status --json
```

This installs the CLI only. Run `cw skills install` next to copy cw's skills, commands and helper scripts into `~/.claude` (see docs/INSTALL.md).

For complete setups with their files, commands, expected output and rollback, see [the operator recipes](../docs/recipes.md).

## Config File Location

```
~/.config/cw/clients.yaml
```

Or, if `XDG_CONFIG_HOME` is set:

```
$XDG_CONFIG_HOME/cw/clients.yaml
```

State is stored at `~/.local/share/cw/` (or `$XDG_DATA_HOME/cw/`).

## Configuration Fields

### Client Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `workspace_path` | path | *required* | Absolute path to the project repository |
| `default_branch` | string | `"main"` | Default git branch |
| `feature_branch_prefix` | string | `"dev"` | Prefix for the per-ticket feature branch the staged pipeline provisions and auto-dev workers push to: `<prefix>/<ticket_id>` (e.g. `dev/662`). A dev-queue row that records its own `branch` (schema v49, #2948) uses that branch instead; cw resolves both through one seam, `cw.models.resolve_feature_branch` |
| `purpose_prompts` | dict | `{}` | Custom prompts per session purpose |
| `worktree_base` | path | *none* | Base directory for git worktree isolation |
| `notifications` | bool | `false` | Desktop notifications on session events. A top-level `notifications: true` key in `clients.yaml` (sibling of `clients:`) turns it on for every client that doesn't set it explicitly |
| `auto_background_threshold` | int \| null | `null` | Auto-background the session after N conversation turns |
| `worker_model` | string \| null | `null` | Pin the model for daemon worker spawns (auto-dev). Forwarded as `--model <id>` to `claude --bg` from both initial spawn and worker resume. Opaque string — no validation. The codex-lane Claude confirm under `review.convergence: clean` also runs on this model (`--model <id>`) when it is set (#2791). |
| `quality_gate_commands` | string \| null | `null` | Per-client override for the gate list named in the `impl`/`debt` session prompts (default: `ruff check, mypy, pytest`). Set it for a client whose stack is not Python, e.g. `"npm run lint && npm test"`. Empty string omits the gate sentence entirely. Opaque string — no validation. Distinct from the `quality_gates:` key removed from `project-config.yaml` by #1616 (that key was unread; this one is read by `get_purpose_prompt`), from the later, live `quality_gates.timeouts` (#2758, per-gate `/prep-pr` ceilings; see [Quality Gate Timeouts](#quality-gate-timeouts-quality_gatestimeouts-2758)) and `quality_gates.autofix` (#3412, per-gate codex fix-loop autofix; see [Quality Gate Autofix](#quality-gate-autofix-quality_gatesautofix-3412)) keys in `project-config.yaml`, and from the CLAUDE.md "## Quality Gates" section (#1744). |
| `operator_github_login` | string \| null | `null` | Override the runtime-resolved GitHub login used for counterparty/self-identity resolution (RFC 0011 S1). Rare multi-account case; the runtime `gh api user` login is authoritative when unset. |
| `occupancy_gate_enabled` | bool \| null | `null` | Per-client rollout override for the #2077 pre-claim worktree-occupancy screen (#2396). `null` inherits the fleet-wide `orchestrator.yaml` setting; `false` skips the precompute for this client only and falls back to post-claim occupancy handling. |
| `blocked_result_requeue_enabled` | bool | `false` | Per-client opt-in for #2401 deterministic-parse `BlockedResult` requeues. Set `true` one client at a time after reconciling any already-requeued deterministic-parse rows/events; missing or unusable client configuration fails closed to terminal handling. Roll back by setting it `false`; inspect `last_blocked_result` and use `cw dev-queue requeue <ticket> -c <client> --from-failed` after operator review. |
| `sentinel_mismatch_veto_enabled` | bool | `false` | Per-client opt-in for #2405's cap-only phantom stage-mismatch veto. `false` retains the pre-#2405 transcript-liveness fallback and logs the cap-only decision as shadow telemetry; set `true` one client at a time to enable the evidence-based `sentinel_mismatch_veto_cap` policy. |
| `gate_block_backoff_enabled` | bool | `true` | Per-client rollout switch for the #2717 gate-block retry backoff (60 s doubling to a 900 s cap after each consecutive `merge_gate_blocked` / `prior_pipeline_pr_open` park). `false` stops stamping new gate waits and releases a gate-owned `next_eligible_at` wait already on a row at the next claim; a usage-limit or spawn-error window is never released. |
| `merge_gate_ignore_paths` | list[string] | `[]` | Per-client paths excluded from Stage 4a's merge-gate file-overlap check before it escalates to a `git merge-tree` conflict probe (#2431) — e.g. a checked-in `mypy-baseline.txt` or lock file nearly every PR touches. Exact repo-relative string match, no globs. Does not excuse a genuine textual conflict in a listed path. The codex FINALIZE semantic auto-resolve (#3542) never resolves a conflict in a listed path: it aborts its merge and parks `merge_conflict_post_push`. Delivered to headless workers via `.claude/cw-context.json` (schema v11), not read from `clients.yaml` directly by the worker. The clean-mode tip rule does not read this list (#2979): it tolerates only a merge git itself would write, so a conflict resolution in a listed path is reviewed like any other. |
| `merge_gate_enabled` | bool | `true` | Per-client switch for the whole Stage 4a merge gate (#2851). `false` makes `auto-dev-finalize.md` skip the open-PR inventory, the overlap filter and the `git merge-tree` probe, so a ticket never parks as `merge_gate_blocked` / `prior_pipeline_pr_open`; the worker proceeds to Step 4b and records `merge gate disabled by client config` in `friction_highlights`. A strict bool: any other value (`"no"`, `0`) fails loud at config load. Delivered to headless workers via `.claude/cw-context.json` (schema v16); a context without the key behaves as `true`. Operator-only (ADR-0020): edit `clients.yaml` by hand. `cw lane set` / `cw config lane set` refuse it and a dispatch worker never writes it. `cw doctor` lists every client with it off (`merge-gate/<client>`). It does not turn off `merge_gate_ignore_paths` guidance: the "regenerate, don't hand-resolve" rule still applies after a rebase. **Risk:** with the gate off, a PR that conflicts with an open sibling PR is created anyway, and whichever merges second needs a manual rebase. There is no fleet-wide switch; set it on each client. |
| `bindings` | Bindings | `{}` | Per-role tool bindings (RFC 0019 R1, #3702): which system plays each of `tickets`, `knowledge`, `code_host` and `chat`, and how each harness reaches it (an MCP realization per harness, or `cli: gh`). `bindings.tickets` replaces `tracker_mcp_gate`; its `preflight` opts the client into the tick-side binding reachability preflight (RFC 0019 H2b, #3744; formerly the pre-dispatch tracker-MCP gate). See [Role bindings](#role-bindings). Schema: `cw schema show bindings` |
| `worker_profile` | WorkerProfile \| null | `null` | The opt-in worker profile (RFC 0022 P1, #4104): a ceiling on the MCP servers, plugins and skills a worker may load, derived from `bindings` plus `extra_mcp_servers` and `extra_plugins`. Absent or `null` keeps today's behavior; `{}` opts in with no extras. A lane's own block replaces this one wholesale. A claude-native worker spawn narrows MCP servers and the output style to it (RFC 0022 P3, #4106), and `cw doctor` reports its reach and any unresolved name on each lane (RFC 0022 P2, #4105). A linked worktree also narrows skills and plugins (RFC 0022 P4, #4107). See [Worker profile](#worker-profile). |
| `outbox` | OutboxConfig | `{enabled: true, max_entries_per_run: 20}` | The outbox drain (RFC 0019 O2, #3706): `enabled` (bool, default `true`) lets the dispatch tick launch a `cw outbox drain` for this client; `max_entries_per_run` (1 to 100, default 20) caps the entries one drain run claims. See [Outbox drain](#outbox-drain). |
| `epic` | EpicConfig | `{max_diff_lines: null}` | The epic size ceiling (RFC 0020 B1, #3783): `max_diff_lines` (int, at least 1, default unset) caps the changed lines of a `cw dev-queue add --base` epic base. Enqueue refuses over it; `cw doctor` reports it as advisory only (`epic-base/<client>/<branch>`); unset means no refusal and no over-ceiling warning (a merge-probe conflict or a suspected branch-protection misconfiguration still warns). See [Epic size ceiling](#epic-size-ceiling). |
| `tracker_mcp_gate` | TrackerMcpGateConfig \| null | `null` | **Deprecated (RFC 0019 R1, #3702): use `bindings.tickets`.** Still accepted: on load it is validated as before, migrated into `bindings.tickets` (`plugin_id` to `mcp.claude-native.plugin_id`, `servers.<backend>` to `mcp.<backend>.server`, `enabled`/`settings_path` to `preflight`) with a once-per-client warning, and setting it beside `bindings.tickets` is an error. Per-client opt-in for the #2442 pre-dispatch tracker-MCP gate. `null` (the default) means the gate never runs for this client and never reads any branch's settings file; there is no fleet-wide `orchestrator.yaml` switch. Sub-fields: `enabled: bool = false` (must be `true` for the gate to run), `plugin_id: str \| null = null` (the exact `enabledPlugins` key your tracker's MCP plugin registers under, e.g. `"linear@acme-marketplace"`; matched verbatim, no `@`-suffix stripping, case-sensitive; applies to **claude-native** rows only since #3055), `settings_path: str = ".claude/settings.json"` (repo-relative file read from the ticket branch via `git show`; claude-native rows only), `servers: dict[str, str] \| null = null` (#3055; keys `codex` / `opencode`, value the MCP server name that backend's config declares for the tracker, e.g. `{opencode: linear}`; applies to that backend's rows only: opencode PLAN/IMPL rows and, since #3060, codex PLAN rows are gated; codex REVIEW is doctor-reported only. On a non-GitHub tracker a codex PLAN row with no usable `servers.codex` parks before spawn, and the PLAN run itself blocks `tracker_mcp_unavailable_pre_dispatch` when the gate is unset). At least one of `plugin_id` or a non-empty `servers` is required. For an opencode row on a non-GitHub tracker, dispatch reads the user-layer `~/.config/opencode/opencode.json` in process and parks the row when `mcp.<server>` is absent or `enabled: false`; a GitHub tracker is never read, an unset tracker fails open with one warning, and any project or system config layer, an `OPENCODE_CONFIG*` env var, a JSONC file or an unreadable file fails open (the reading is UNKNOWN). The check is declaration-only: `cw doctor` (`harness-capabilities/<client>/<lane>/<backend>` since RFC 0019 H2b #3744; the retired `tracker-mcp/<client>/<lane>/<backend>` before it) says "declared in <path>; auth, env and headless load unverified". Before a PLAN/IMPL-stage claude-native ticket is claimed, a branch whose settings file parses but whose `enabledPlugins` (an object of `"<plugin>@<marketplace>": bool`, or a list of plugin ids) lacks `plugin_id` or sets it `false` is parked `BLOCKED_ON_USER` (disposition `binding_unreachable` since #3744, `tracker_mcp_gate` before; a codex row with no usable `servers.codex` parks `binding_unbound`) instead of spawned. Fails open — spawn proceeds, reason logged once — when the branch does not exist yet, the file is missing, the JSON is malformed, or `enabledPlugins` is absent or an unrecognized shape. |
| `mechanical_conflict_repair` | MechanicalConflictRepairConfig \| null | `null` | Per-client opt-in for the #2917 `repair_mechanical_conflict` review recipe: presence of the entry is the opt-in (with `review_recipes_enabled: true`), and a lane or ticket `review_recipes: {repair_mechanical_conflict: false}` vetoes it, while `true` without an entry never fires. When a shipped PR's conflicts all match `paths`, the recipe merges `origin/<default>` into the branch in a scratch tree, runs `repair_command`, checks nothing outside `paths` changed, runs `verify_command`, and force-pushes with a lease. Sub-fields: `paths: list[str]` (required, non-empty; anchored repo-relative globs, `**` crosses directories and `*` does not; no leading `/` or `./`, no trailing `/` (use `dir/**`), no `.`/`..` segment, no backslash), `repair_command: list[str]` and `verify_command: list[str]` (required argv lists, no shell; a relative `argv[0]` containing `/` is read from the currently checked-out working tree of the client's git directory (`repo_path`, or `workspace_path` for a legacy client), never the PR branch and never the default branch: cw fetches but does not update that checkout, so a missing or stale script shows up as `repair_failed` / `check_failed`; use an absolute path or a bare `PATH` name to avoid depending on it), `repair_timeout_seconds: int = 300` and `verify_timeout_seconds: int = 120` (each 1-600; they bound nothing: the repair runs in a detached job and no command is stopped by a clock (#4269), so the dispatch tick never waits on it; their sum is the age at which a running job is signalled once as `session.needs_attention` with `paused_status: repair_job_slow`). Unknown sub-keys fail loud. Operator view: [`docs/dispatch-runbook.md`](../docs/dispatch-runbook.md#declared-path-conflict-repair-repair_mechanical_conflict-2917). |
| `worktree_setup` | list[list[string]] | `[]` | Opt-in commands dispatch runs in a ticket's worktree before its first worker spawns (#4445), and an isolation reviewer runs in its own worktree (#4389). Argv lists, no shell. Empty runs nothing. Dispatch runs them on the host, outside any worker sandbox, and they have no timeout: read [Worktree setup](#worktree-setup) before setting it. |
| `worker_effort` | string \| null | none (medium on claude-opus-5-5 pins) | Effort level for daemon worker spawns, forwarded as `--effort <level>` to `claude --bg` from both initial spawn and worker resume (#2350). Closed set: `low`, `medium`, `high`, `xhigh`, `max`, or `inherit` (no flag; the operator's effort applies, also on an Opus 5.5 pin). An explicit level is always forwarded, on any model. Unset forwards `medium` only on a full `claude-opus-5-5*` id; unset on any other model, or with no `worker_model`, emits no flag. No per-stage override: effort follows the effective model (`stage_config.model or worker_model`). |
| `review` | ReviewConfig | `convergence: blocking` | Per-client review convergence mode (#2787). Sub-fields: `convergence: blocking \| clean = blocking`, `max_cycles: int = 8` (a clean-mode backstop on fix cycles dispatched in the current epoch, ignored in `blocking` mode, where the cap stays 5), `confirm_backend: codex \| claude \| none` (unset resolves to the family that differs from the loop's: `codex` for the Claude-native loop, `claude` for a codex lane, and `claude` for an opencode lane, whose loop has no confirm family), `default_merge_tolerance: bool = true` (#2815, #2979; clean mode only, inert in `blocking`: finalize's tip check accepts a merge of `origin/<default-branch>` made after the last clean round when git itself would have written it (no conflict resolution, no hand edit), whatever files it touches and on every loop backend; `false` restores the strict rule, where any commit after the last clean round, a merge included, forces another review round (claude-native: full or delta, as `cw review converge basis` says); since #2861 the same setting also governs `cw review converge init`, `converge status` and the dispatch REVIEW staleness gate, and `false` makes all three strict too; see `docs/dispatch-runbook.md` "Default-branch merge policy (#2979)"; a merge that carries a conflict resolution or a hand edit is reviewed over the resolution alone by `cw review converge delta-confirm` (#2980), which needs no key of its own and is off whenever this is `false`; the retired `default_merge_delta_confirm` key, #2918, is stripped on load with a one-time warning: delete it from `clients.yaml`), `confirm_reentry: bool = true` (#2807; clean mode only, inert in `blocking`, and only on a codex REVIEW lane whose codex fix loop is enabled: a Claude confirm round that finds MUST_FIX findings re-enters the codex fix loop in the same session with those findings as seeds, and a requeue after such a park seeds the first loop, instead of parking with an unseeded requeue as the only exit. Bounded by `max_cycles` (each dirty confirm is charged one fix cycle) and oscillation, plus the wall-clock budget only when one is passed (`cw codex run --wall-clock-budget-seconds`; dispatched lanes pass none); worst case `effective_max_cycles + 1` codex loop runs (9 at the clean default), each with a full codex review and one Claude confirm; fix cycles dispatched per epoch stay bounded by `max_cycles` (#2816). `false` restores the park on the first Claude MUST_FIX (a requeue that finds the ledger `awaiting_confirm` at HEAD runs only the confirm, so a dirty confirm there parks and the next requeue seeds the loop); not stamped into `.claude/cw-context.json`), `engine: ReviewEngineConfig \| null = null` (#3036; the repo's own review skill as the round engine, requires `convergence: clean`; see [Review Engine](#review-engine)), `attestation: ReviewAttestationConfig \| null = null` (#3040; extra migration-renumber rules for `cw review attestation check`, valid in either mode; `pr_section: bool = false` (#3043) also writes the `## Review sign-off` section into the PR body; see [Review Attestation](#review-attestation)). `debt_autoenqueue: ReviewDebtAutoEnqueueConfig \| null = null` (#3045; presence is the toggle, see [Review Debt Auto-Enqueue](#review-debt-auto-enqueue-reviewdebt_autoenqueue-3045)). `blocking` is today's behavior, byte for byte. `clean` runs review rounds (later loop rounds may be delta) until a round returns no new accepted findings, then one independent confirmation round in `confirm_backend`; an unavailable backend blocks the ticket (`confirm_backend_unavailable`, uncharged) rather than skipping the round, and `none` is the explicit opt-out the sentinel records. Clean mode applies to the Claude-native `/auto-dev-review` and `/prep-pr` prose and to the codex REVIEW lane (#2791: the `cw codex run` driver records the codex loop and, when `confirm_backend` is unset, runs an independent `claude -p` confirm) and to the opencode REVIEW lane (#2806: the opencode agent drives the ledger from its prompt with `cw review converge ... --loop-backend opencode` and runs the confirm round through `cw review confirm`); the removed `local` (aider) backend wrote no convergence ledger and is no longer accepted (#3995: a `clients.yaml` naming it fails to load), and a lane whose backend is an unrecognized string is blocked before any agent runs (`unknown executor backend`) and reported by `cw doctor` on a `clean` client as `[FAIL] review-convergence/<client>/<lane>`; rows parked before RFC 0019 H2 (#3709) on a backend with no ledger carry `clean_review_unsupported_backend` (#2797). **Default-on egress on opencode lanes:** an opencode-lane client under `convergence: clean` with `confirm_backend` unset runs its confirm round as `cw review confirm --backend claude`, which sends the diff, plan and ticket context to Claude under the operator's own Claude login, in the same reviewer sandbox as the codex lane (below). On an opencode lane `confirm_backend: codex` is not an opt-out: it is independent of the opencode loop and sends the same context to Codex instead, so `confirm_backend: none` is the only no-egress choice, and it forfeits the independent round (the ledger converges on the opencode agent's own loop round alone). Tickets already parked on `clean_review_unsupported_backend` from an opencode lane begin this egress on their first requeue after the upgrade; set `review.confirm_backend: none` before requeueing to avoid it. `confirm_reentry` is inert on opencode lanes (there is no codex fix loop to re-enter; a dirty confirm sends the agent back to its own loop). **Default-on egress on codex lanes:** a codex-lane client under `convergence: clean` with `confirm_backend` unset sends its diff, plan and ticket context to Claude under the operator's own Claude login, starting with the release that ships #2791; `confirm_backend: none` or `confirm_backend: codex` is the opt-out (both converge on the clean codex round alone, and the sentinel records which). The reviewer runs `claude -p` with `cwd` at the task worktree, the tool set `Read,Grep,Glob` only, `--permission-mode dontAsk`, empty settings sources (no operator or project hooks), no MCP servers and no `--add-dir`. The prompt carries the diff, the approved plan (`.cw/plan.md`), the ticket title and body, the ticket's comments (every comment the pipeline did not post itself, fetched live from the tracker), the finding dispositions an operator already settled, and the repo's review configuration (reviewer agent specs, `.claude/review-extras.md`, the `CLAUDE.md` quality gates and ruff settings). Beyond the prompt, `Read`, `Grep` and `Glob` can pull any file under the task worktree into Claude's context, untracked and gitignored files included (`.env`, `.claude/settings.local.json`, `.cw/` state); Claude Code (not cw) enforces the worktree boundary: a direct read of a path outside the worktree was denied on the `claude` version where the envelope was captured, but symlinks inside the worktree that point outside it were not exercised, so their targets are not verified as unreadable. On a codex lane the only hard boundary is the operator's `review.confirm_backend` opt-out (`codex` or `none`); on an opencode lane only `none` avoids egress. The confirm runs on `client.worker_model` when that is set, and on Claude's own default model otherwise. **Uncapped confirm spend (#2812):** there is no spend ceiling and no setting for one; the bounds are `max_cycles`, the wall-clock budget (only when one is passed) and the loop iteration backstop, and the CLI's self-reported cost is not recorded (INFO log line only). Set `confirm_backend: none` or `convergence: blocking` to bound cost (ADR-0021). A reviewer that changes the worktree's HEAD or `git status` parks the ticket: on a codex lane as `codex_review_worktree_mutated`; on an opencode lane `cw review confirm` exits 4 (cause `worktree_mutated`) and the agent parks `agent_block`. Raising `review.max_cycles` releases a `max_cycles` stop on a same-tip requeue, taking effect when the requeued session spawns. The worker reads it from `.claude/cw-context.json` (schema v15). An interactive `/auto-dev` or `/auto-dev-review` run on a `clean` client refuses and must be dispatched through `cw dev-queue`. `tolerated_worktree_paths: list[str] = []` (#3693; opt-in, exact repo-relative paths only, no globs, at most 16 entries of at most 200 characters; `[]` is the default and changes nothing; read from the live client config, not stamped into `.claude/cw-context.json`; honored by the dirty-start check, the post-review mutation check and every read-only role's turn guard (#4249: codex reviewers, plan stations, engine roles and aggregator, the codex PLAN and FINALIZE turns, Claude confirm roles), which tolerate any `git status` for that exact path with no content check and log one WARNING per evaluation naming the path and the check; a guard never restores a tolerated path, and a commit that touches one is preserved untouched instead of reset; it does NOT reach the finalize `DIRTY_TREE` gate or any project-owned script, so the finalize half still needs the restore-then-requeue workaround). Example: `review: {convergence: clean, max_cycles: 8, confirm_backend: codex}`. |
| `repo_path` | path | *none** | Shared repo path (worktree mode) |
| `branch` | string | *none** | Branch name (worktree mode) |
| `large_tier_release` | `approval` \| `attestation` \| `off` \| null | `null` (= `approval`) | Client-level default of the per-lane `large_tier_release` setting (#4209); a lane's own value wins. See [Large-Tier Release](#large-tier-release-4209) below. |
| `impl_gate` | `manual` \| null | `null` | Stop every ticket of this client before implementation until a person approves it (#4420). A lane can add this stop but cannot turn it off. See [Stage Stops](#stage-stops-4420). |
| `review_gate` | `manual` \| null | `null` | The same stop before review (#4420). See [Stage Stops](#stage-stops-4420). |
| `finalize_gate` | `manual` \| null | `null` | Stop every ticket of this client before finalize until a person approves it. A lane can add this stop but cannot turn it off; `null` falls back to `default_finalize_gate`. See [Stage Stops](#stage-stops-4420). |
| `lanes` | list[LaneConfig] | `[]` | Named dispatch lanes (a scheduling boundary for dev-queue tickets; manage with `cw lane add/ls/pause/resume/rm/set` — `cw lane set` (alias `cw config lane set`, #2697) writes only `max_parallel` and `attempt_ceiling`, keeps the file's comments, refuses every other key and refuses inside a dispatch worker — target with `cw dev-queue add --lane` / `cw dev-queue move`). Each lane has `name` (required), `max_parallel: int = 1`, `priority: int = 0`, `paused: bool = false`, `description: str = ""`, `reap_policy: "signal_only" | "auto" | null = null` (null inherits the global `reap_policy` from `orchestrator.yaml`), `pipeline: PipelineConfig | null = null` (per-lane per-stage executor override — see [Pipeline Configuration](#pipeline-configuration--per-stage-model-pinning) below), `worker_profile: WorkerProfile | null = null` (RFC 0022 P1, #4104; replaces the client block wholesale, and opts the lane in even when the client has no block — see [Worker profile](#worker-profile) below), `signoff: "operator" | null = null` (RFC 0007 Phase 3 — see [Operator Signoff Gates](#operator-signoff-gates-rfc-0007-phase-3) below), `impl_gate: "manual" | null = null` and `review_gate: "manual" | null = null` (#4420, a stop before implementation or review; null inherits the client's key; see [Stage Stops](#stage-stops-4420) below), `gate_recipes: dict[str,bool] | null = null` (RFC 0009 Phase 4 — per-lane gate-recipe enablement; see [Gate Recipe Enablement](#gate-recipe-enablement-rfc-0009-phase-4) below), `review_recipes: dict[str,bool] | null = null` (RFC 0010 Phase 3 — per-lane review-recipe enablement; see [Review Recipe Enablement](#review-recipe-enablement-rfc-0010-phase-3) below), `park_on_abandoned_exit: dict[str,bool] | null = null` (#2135 — per-lane enablement of the Stop-hook abandoned-exit park; see [Abandoned-Exit Park Enablement](#abandoned-exit-park-enablement-github-2135) below), `large_tier_release: "approval" | "attestation" | "off" | null = null` (#4209 — what clears finalize's large-tier ship check for the lane; `null` defers to the client's `large_tier_release`, then to `approval`; see [Large-Tier Release](#large-tier-release-4209) below), `codex_review_tiers: dict[str,bool] | null = null` (#2210 — per-lane enablement for the codex review ledger's optional matching tiers; the one recognised key is `claim_suppression`; an unrecognised key fails loud at config load; see [Codex Claim-Match Suppression Gate](#codex-claim-match-suppression-gate-2210) below), `codex_fix_loop_enabled: bool | null = null` (#1553, #2541 — lane override for the codex backend's autonomous MUST_FIX fix loop; `true` opts the lane in, `false` opts the lane out of a globally enabled `default_codex_fix_loop_enabled`, `null` defers to the global `default_codex_fix_loop_enabled` in `orchestrator.yaml`; see [Codex Fix-Loop Gate](#codex-fix-loop-gate-1465) below), `codex_fix_loop_growth_guard_enabled: bool | null = null` / `codex_fix_loop_stall_cycles: int | null = null` (#2633 — lane overrides for the fix loop's heuristic growth guards and its divergence stall count; `null` defers to the matching global in `orchestrator.yaml`; see [Codex Fix-Loop Guards](#codex-fix-loop-guards-2633) below), `attempt_ceiling: int | false | null = null` (#1751 — lane override for the global attempt ceiling; `null` defers to `global_attempt_ceiling` in `orchestrator.yaml`, `false` disables the ceiling for this lane; see [Per-Lane Attempt Ceiling](#per-lane-attempt-ceiling-1751) below), `busy_wait_guard_enabled: bool | null = null` / `busy_wait_guard_repeat_threshold: int | null = null` / `busy_wait_guard_window_seconds: int | null = null` (#1946 — lane overrides for the `cw guard-busy-wait` PreToolUse hook; `null` on any of the three defers to the matching global in `orchestrator.yaml`; see [Busy-Wait Guard](#busy-wait-guard-1946) below), `subagent_spawn_guard_enabled: bool | null = null` (#2211 — lane override for the `cw agent-spawn-pre` spawn-shape policy; `null` defers to the global default in `orchestrator.yaml`; see [Subagent Spawn Guard](#subagent-spawn-guard-2211) below), `background_tool_guard_enabled: bool | null = null` (#2303 — lane override for the `cw background-tool-guard-pre` guard; `null` defers to the global default in `orchestrator.yaml`; see [Background Tool Guard](#background-tool-guard-2303) below), `disposition_drift_check_enabled: bool | null = null` (#2232 — lane override for the review ledger's drift check; `null` defers to the global default in `orchestrator.yaml`; setting it `false` also refuses to arm this lane's claim tier; see [Disposition Drift Check Gate](#disposition-drift-check-gate-2232) below). When no lanes are declared, a single implicit `default` lane is synthesized. |
| `pipeline` | PipelineConfig | standard 4-stage pipeline, no per-stage models | Per-stage executor configuration (RFC 0005): `stages` (default `[plan, impl, review, finalize]`) and `executors` (default `{}`). See [Pipeline Configuration](#pipeline-configuration--per-stage-model-pinning) below. |

\* Either `workspace_path` OR both `repo_path` + `branch` must be set.

### Worktree setup

`worktree_setup` (#4445) prepares a fresh ticket worktree, for example by
installing dependencies, before any worker starts in it. The same commands
prepare the worktree of each [isolation reviewer](#isolation-reviewers).

```yaml
worktree_setup:
  - ["npm", "ci"]
```

- **Default `[]`.** Nothing runs. cw detects no package manager and has no
  default command.
- **Argv lists, no shell.** Each command is a non-empty list of non-empty
  strings; a plain string is refused at load. Commands run in order with the
  worktree as the working directory, for every backend and stage.
- **Dispatch runs them on the host**, outside any worker sandbox, with the
  dispatcher's environment minus `GIT_*`.
- **They execute the branch's content**, for example npm lifecycle scripts,
  including on adopted PR branches. Setting the key accepts that.
- **They must leave the tracked tree clean.** Use `npm ci` or
  `uv sync --locked`; a changed lockfile makes codex IMPL block on a dirty start.
- **No timeout.** While a command runs, the dispatch loop stops for every
  client it serves: completion consumption, PR state and merge steps,
  `dispatch_tick` and its reconcile, and the stale-client watchdog.
- **Once per worktree.** `.cw/worktree-setup.done` in the worktree records a
  digest of the commands. Editing the list runs them again; a changed lockfile
  or HEAD does not. Delete the marker to force a rerun.
- **The log is unredacted command output.** `.cw/worktree-setup.log` holds the
  output of the last command that ran. Events and cw's own logs name only the
  command's position, its first argument, the exit code and the log path, so
  keep credentials out of the first argument.
- **A failure parks the row** `worktree_setup_failed`, uncharged, and no worker
  starts. See the
  [runbook](../docs/dispatch-runbook.md#worktree_setup-4445).
- **An older cw rejects the key** at config load. Remove it before downgrading.

#### Isolation reviewers

On a large diff, some claude-native reviewers run in their own git worktree
(#4389). Each prepares it with `cw worktree setup -c <client>`, which runs the
same `worktree_setup` commands, so the reviewer can run the project's tests.

- **They must be safe to run concurrently in several trees** of the same
  repository. Write only inside the worktree and package caches.
- **They run inside the reviewer's permission and sandbox environment**, not on
  the dispatcher, with that environment minus `GIT_*` and `VIRTUAL_ENV`.
- **A failure does not fail the review.** That reviewer runs no tests and says so
  in a `read-only:` note. `cw doctor` warns after two failures in a row.
- **Keep them under 180 seconds.** A setup that outlives the subagent ceiling has
  no exit status, and that reviewer reports `degraded`.

See the [runbook](../docs/dispatch-runbook.md#worktree_setup-4445).

### Review Engine

`review.engine` (#3036, RFC 0017) names a repo's own review skill as the round
engine for that client. cw keeps the review workspace, convergence ledger, fix
loop, confirm round and gates; the engine runs each review round and writes a
JSON summary that cw validates strictly (`cw review engine validate FILE`, and
`docs/headless-contract.md` section 12 for the schema).

```yaml
review:
  convergence: clean
  engine:
    skill: repo-review
```

- **Default `null`.** The block's presence is the opt-in. There is no
  `enabled` flag and no schema-version pin.
- **`skill: str` (required).** A bare skill name matching
  `ENGINE_SKILL_NAME_RE = ^[A-Za-z0-9][A-Za-z0-9_.-]*$`, matched against the
  whole value. Empty values, `/`, `..`, `:`, whitespace (a trailing newline
  included) and a leading `.`, `_` or `-` are rejected, and the error names the
  value. The `plugin:skill` form is not accepted: the repo provides the skill
  files, and cw probes for nothing.
- **`requires_runtime_capabilities: list[str] = []` (#3790).** Runtime-capability
  slugs this engine needs a REVIEW runner to declare. A slug is lowercase letters,
  digits, `_`, `.` or `-`, starting with a letter or digit, at most 64 characters,
  and no `..`. The list is sorted and de-duplicated, and capped at 16 raw entries.
  The runner side is `pipeline.executors.review.runtime_capabilities` on the client
  or on a lane. That list is REVIEW-only (any other stage is refused at load) and
  replaces the client's list wholesale for a lane that declares its own REVIEW
  executor. Both keys are operator-owned: read from `clients.yaml` only, never from
  `cw-engine.json` or the PR branch, not writable by `cw lane set`, and not stamped
  into `.claude/cw-context.json`. A row whose lane runner lacks a required slug is
  parked `review_capability_unmet` before claim: no spawn, no attempt charged, and
  the stage stays REVIEW. Release with `cw dev-queue requeue`. To re-lane instead,
  pause the incompatible lane (`cw lane pause`), then `cw dev-queue requeue`, then
  `cw dev-queue move --to <lane>` (`move` needs the row PENDING, and without the
  pause a dispatch tick may re-park it first), then `cw lane resume`. `cw doctor` warns
  `review-capability/<client>/<lane>` for such a lane; the warning is advisory.
- **Unknown sub-keys fail loud** at config load.
- **The engine requires `convergence: clean`, stated explicitly.** The rule
  checks the effective value, so the default `blocking` is rejected too, in
  either key order, with
  `review.engine requires review.convergence: clean (got blocking)`. A
  re-raised deferred fingerprint staying deferred needs the clean-mode ledger.
- **Claude-native and codex review lanes (#3216, #4332).** A codex lane runs
  the engine one of two ways, chosen by the skill on the default branch. With a
  `cw-engine.json` manifest beside `SKILL.md`
  (`docs/headless-contract.md` section 12.14): one `codex exec` per declared
  role, then one read-only aggregation turn. With no manifest (#4332, RFC 0025
  A1, section 12.10): one `codex exec` turn that reads the skill and writes the
  summary itself. Either way a round reviews the prior head when the ledger
  supports a delta (section 12.10), or the full branch diff otherwise.
  A codex lane whose manifest is invalid or does not declare codex, and every
  opencode REVIEW lane, parks its REVIEW rows as
  `review_engine_unsupported_backend` (`retry_eligible: false`) instead of
  running the built-in roster. There is no load-time lane cross-check.
  `cw doctor` reports each such lane as the advisory warning
  `review-engine/<client>/<lane>` (names only, not gated on `is_clean`): a
  codex lane with an invalid manifest (naming the cause and
  `reason: field_path`), a codex lane whose manifest cannot be read ("cannot be
  verified", never a pass), and any opencode lane. A claude-native lane, a
  codex lane whose manifest loads, and a codex lane with no manifest get no
  warning.
  `cw review converge config` emits the `engine` and `engine_error` keys for
  `--loop-backend claude-native` and `codex`, and null for the others.
- **An all-codex engine lane needs `review.confirm_backend: none` or `codex`.** See "All-codex lane (RFC 0018 D1, #3064)" below for the full lane setup.
  The confirm-backend default is unchanged: after a codex engine pass the
  default independent confirm round is Claude. Set `confirm_backend: none` (no
  confirm; the ledger converges on the engine round) or `codex` to keep every
  review call on codex.
- **Delivery in `.claude/cw-context.json` (schema 19).** `ReviewConfig.to_context()`
  stamps `review.engine` as `{skill}` (or `null`) from schema
  version 19; a context below 19 reads as no engine. The round commands
  (`cw review engine materialize`, `record`) and `converge config`
  read it from there, because the context is the one channel a dispatched
  worker can read.
- **The skill is read from the default branch.** `materialize` copies the
  skill directory out of the default branch's git tree, never from the working
  tree, so a branch that edits the skill is still reviewed by the
  default-branch copy. Files the engine reads or runs outside the skill
  directory run as the ticket branch has them.
- **Residual risk: a stale context below schema 19.** A worker session that
  started before an upgrade keeps the context it was spawned with. Dispatch
  re-stamps the context on every spawn, so only a session running across the
  upgrade is exposed: it reads as no engine and runs the built-in roster for
  that session. cw accepts this rather than refuse old contexts, because
  refusing would break sessions that are running. Requeue the ticket to pick up
  the engine.
- **Operator controls.** `cw review converge operator-settle --outcome defer`
  accepts an engine MUST_FIX finding for the run, by fingerprint (a
  `coverage.*` or `acceptance.*` finding cannot be deferred). Engine findings
  are never rejected. See `docs/dispatch-runbook.md` for the sequence.

### Review Attestation

`review.attestation` (#3040, RFC 0017 II1) configures the verifier of the
head-pinned review sign-off attestation, `cw review attestation check`
([headless-contract.md](../docs/headless-contract.md) section 13). It has two
keys:

- `renumber_patterns: list[{path_glob, line_regex}] = []` extends, never
  replaces, the default migration-renumber rules (`**/alembic/versions/*.py`
  and `**/migrations/versions/*.py` with the alembic `revision =`,
  `down_revision =`, `Revision ID:` and `Revises:` lines). A later commit that
  renames a file matching `path_glob` and edits only lines matching
  `line_regex` (Python `re.search`) keeps the attestation valid. `path_glob`
  follows the `mechanical_conflict_repair.paths` rules; `line_regex` must
  compile. Unknown keys are rejected.
- `pr_section: bool = false` (#3043, RFC 0017 II2) opts the client into the
  `## Review sign-off` section that `cw review signoff render` writes into the
  PR body (headless-contract section 13.7). It is read from the live config and
  never stamped into the context. Example: `review: {attestation: {pr_section: true}}`.

The verifier tolerates a clean merge of the default branch after the attested
head only for a client with `review.convergence: clean` and
`review.default_merge_tolerance` on (the default in clean mode) whose
convergence ledger still names the attested head. A default client
(`convergence: blocking`) or one with `default_merge_tolerance: false`
tolerates no merge: its attestation reads `invalid:untolerated_commit` at the
first merge commit. CHANGELOG-only commits, pure renames and migration
renumbers are tolerated for every client. The verifier reads all of this from
the live `clients.yaml`, never from the worker's `.claude/cw-context.json`.

```yaml
review:
  attestation:
    renumber_patterns:
      - path_glob: "db/migrate/*.rb"
        line_regex: "^\\s*version:"
```

### Role bindings

`bindings` (RFC 0019 R1, #3702) names, per role, the external system a client
uses and how each harness reaches it. The roles are closed: `tickets`,
`knowledge`, `code_host` and `chat`; any other key is rejected. Each role is
optional and takes:

- `system` - the system playing the role. For `tickets` it is
  `github-issues` or `linear` (or unset); for the other roles a free-form,
  non-blank name.
- exactly one realization: a non-empty `mcp` map, or `cli: gh`.
  - `mcp` is keyed by harness (`claude-native`, `codex`, `opencode`; `local`
    is rejected because the local backend was removed, #3995). Each entry sets exactly
    one of `server` (the MCP server name the harness's own config declares)
    or `plugin_id` (claude-native only: the `enabledPlugins` key). On
    `tickets` an entry may also map operations (`get`, `list_comments`,
    `comment`, `close`, `create`) to tool names in `tools`; other roles get
    an operation set by RFC amendment, so `tools` is rejected there.
  - `cli: gh` is the existing GitHub client, allowed on `tickets` (with
    `system: github-issues`) and `code_host` (with `system: github`) only. Any
    other value, argv templates included, is rejected.
- `tickets` only: `operator_ids` (the operator's tracker identities, kept as
  written; empty by default). On GitHub an entry is the commenter's login,
  compared casefolded, and GitHub reads the list only to authorize a
  plan-approval comment token (empty means row evidence only). On a
  non-GitHub tracker a snapshot comment binds a stage (operator comments,
  steering, the approved plan) only when its `author_id` equals one of them,
  compared casefolded, so empty ids bind nothing; the claude-native bindings
  block lists them.
  Snapshot comments are ordered oldest first and "newest" means the last
  qualifying comment in that order. `preflight` (`enabled: false`, `settings_path:
  .claude/settings.json`), the opt-in for the tick-side binding reachability
  preflight (RFC 0019 H2b, #3744; formerly the tracker-MCP gate described
  under `tracker_mcp_gate` above). With `preflight.enabled`, a PENDING row
  whose stage needs the tickets binding (`STAGE_NEEDS`: claude-native and
  opencode PLAN/IMPL, codex PLAN; codex FINALIZE reads the snapshot) parks `BLOCKED_ON_USER` before
  claim when its harness verifiably cannot reach it: `binding_unreachable`
  (plugin or server absent or disabled), `binding_unbound` (codex on a
  non-GitHub tracker with no usable `mcp.codex.server`) or
  `binding_tool_missing` (a declared `mcp.codex.tools` name is excluded by the
  codex `enabled_tools` allowlist on that server; codex is the only harness
  with a tool-list source today, every other harness's tool check is
  `unknown` and fails open). Every unknown read fails open.

`cw doctor` reports `bindings/<client>`: FAIL when `bindings.tickets.system`
differs from the project's `tracking.primary.system`, and a warning when
either is unset. A client migrated from `tracker_mcp_gate` has no `system` and
warns until you set it.

`cw doctor` also reports `harness-capabilities/<client>/<lane>/<backend>`, one per lane and backend: the stages the lane routes to that backend beside what the backend declares (RFC 0019 H1, #3708), and the tickets binding's reach for that backend: `reachable`, `unreachable`, `unbound`, `unknown` (a skipped or unreadable read, or the claude-native branch read doctor cannot make) or `not needed`, plus the tool-name check where tools are declared. Since RFC 0019 H2b (#3744) it absorbs the retired `tracker-mcp/<client>/<lane>/<backend>` check. It never warns. It fails when a routed stage is undeclared (the executor stage pre-flight parks such a spawn as `stage_unsupported` before any agent runs, RFC 0019 H2, #3709) or when the client opted into `bindings.tickets.preflight` and the dispatch tick would park the row (`binding_unreachable`, `binding_unbound`, `binding_tool_missing`). Inspect the declaration shape with `cw schema show harness-capabilities`. When a worker profile resolves for the lane, the row adds a profile clause (RFC 0022 P2, #4105): `profile applied`, `profile partly applied (not narrowed: <categories>)` or `profile not supported`, plus any extras the backend cannot honour. On a harness whose MCP narrowing is `narrowable`, the clause also names each unresolved server or plugin, or says `profile not applied` with the cause, as checked from the main checkout. When the operator settings a claude-native spawn narrows from cannot be read, the clause reads `profile partly applied (not narrowed: skills)` and adds `settings read failed: <path>: <reason>`. It is still not a record of what a spawn narrows, and it never changes the row's OK or FAIL.

GitHub Issues through the GitHub client:

```yaml
bindings:
  tickets:
    system: github-issues
    cli: gh
  code_host:
    system: github
    cli: gh
```

Linear over MCP, with the pre-dispatch gate on:

```yaml
bindings:
  tickets:
    system: linear
    mcp:
      claude-native:
        plugin_id: linear@acme-marketplace
      codex:
        server: linear
      opencode:
        server: linear
    operator_ids: [operator-a]
    preflight:
      enabled: true
```

#### Tool names (`mcp.<harness>.tools`)

A realization may name the MCP tool behind each ticket operation with
`tools`, keyed by `get`, `list_comments`, `comment`, `close` and `create`.
The codex PLAN turn and the tracker-IO turn read `get`/`list_comments` and
`comment`/`list_comments` from it; a tool it does not name keeps the built-in
Linear default (`get_issue`, `list_comments`, `create_comment`). Names are
`[A-Za-z0-9_-]+`. Example for a host whose Linear plugin exposes these names:

```yaml
bindings:
  tickets:
    system: linear
    mcp:
      codex:
        server: linear
        tools:
          get: linear_get_issue
          list_comments: linear_list_comments
          comment: linear_save_comment
```

#### The Bindings block (`cw-context.json`, prompts)

cw renders one delimited `Bindings` block per client and harness, from the
`bindings` block above and the project tracker (`tracking.primary.system`).
It tells the agent how to read and post on the `tickets` system and which
system plays each other role. The block is written into each worktree's
`.claude/cw-context.json` as `bindings_block` (schema v21), and inlined into
the codex PLAN/IMPL/FINALIZE prompts and the opencode PLAN/IMPL prompts, so
the context key and the prompt carry the same bytes. REVIEW stages carry no block.

A client with no `bindings` is read from the project tracker: `github-issues`
gets the `gh` lines, any other system gets the generic MCP line with no tool
names, and no tracker at all gets "Tracker unknown".

**Migrated `tracker_mcp_gate` on a GitHub-tracker client.** A leftover gate on
a GitHub client remains inert, as before. Its migrated binding (MCP realization,
no `cli`, no `system`) uses the effective project tracker: the bindings block
renders the `gh` lines and codex PLAN has no MCP target. On a non-GitHub project,
the migrated binding still names the MCP server for that harness. `cw doctor`
warns about the unset `system`; replace the stale gate with
`bindings: {tickets: {system: github-issues, cli: gh}}` when configuring GitHub
explicitly.

**Manual dogfood check (not automated).** Real harnesses are checked by hand
after a change to the renderer:

1. Add the `bindings` block to this client's entry in your `clients.yaml`
   (it is not checked in). Confirm `cw doctor` shows `bindings/<client>` ok.
2. `cw dev-queue add` one throwaway ticket per installed lane (claude-native,
   codex, opencode).
3. In each worktree, read `.claude/cw-context.json`'s `bindings_block`
   (claude-native, codex, opencode). Confirm exactly one block naming `gh` for
   `tickets` and `code_host`.
4. For codex and opencode, the in-prompt block is byte-identical to the context
   key. The prompt is not persisted unredacted, so the context key is the
   observable.

### Worker profile

`worker_profile` (RFC 0022 P1, #4104) is an opt-in block on a client and on a
lane. It names a ceiling on what a worker session may load: the MCP servers,
the claude-native plugins and the skill sources. The config and a pure resolver
(`cw.worker_profile.resolve_worker_profile`) came first (#4104). RFC 0022 P2
(#4105) adds one reader: `cw doctor` reports the profile's reach on each lane
(see [Context narrowing](#context-narrowing)). The resolver itself is unchanged.
RFC 0022 P3 (#4106) applies to MCP and output style. A claude-native worker spawn or
daemon resume of an opted-in client or lane loads only the resolved MCP servers
and no output style (see [What a profiled spawn does](#what-a-profiled-spawn-does)).
A linked worktree also narrows its skill listing and plugins (RFC 0022 P4, #4107, see [Skill listing](#skill-listing)).

```yaml
clients:
  acme:
    workspace_path: /path/to/acme
    bindings:
      tickets:
        system: linear
        mcp:
          claude-native: {plugin_id: linear@acme-marketplace}
          codex: {server: linear}
    worker_profile:
      extra_mcp_servers: [notion]
      extra_plugins: []
    lanes:
    - name: fast
      worker_profile: {}        # this lane: bound roles only, no extras
```

**Opt-in.** An absent key or `null` is today's behavior; `{}` opts in with no
extras. Presence of the block is the opt-in, at lane level as at client level.
A client and lane that write no `worker_profile` block behave exactly as today.
A `worker_profile` block on a lane under a client with no `worker_profile`
opts that lane in, matching `pipeline`, which also works with no client block.
A lane block is an explicit operator action, so nothing is narrowed silently.
The resolver returns the lane's block when present, otherwise the client's,
otherwise none; there is no cross-field load check.

**Keys.** `extra_mcp_servers` and `extra_plugins`, each a list of names. Each
entry is stripped; a blank entry or a duplicate (after stripping) fails config
load. Entries are opaque: there is no charset rule. `extra_plugins` entries are
claude-native `enabledPlugins` keys, like a binding's `plugin_id`.

**Derivation.** For a harness, `mcp_servers` is the `server` of each bound
role's realization for that harness, in role order `tickets`, `knowledge`,
`code_host`, `chat`, then `extra_mcp_servers`. `plugins` is the `plugin_id` of
each plugin-realized claude-native role, then `extra_plugins`. Skills come from
the repo's own `.claude/` tree. A `cli` role, or a role with no realization for
that harness, contributes nothing. An unknown backend string resolves to empty
sets. Order is fixed and stable, and a repeated name appears
once (first occurrence wins).

**Lanes.** A lane block replaces the client's block wholesale, extras
included; it never merges with it. There is no per-lane opt-out under a
profiled client, and a lane `{}` means "profile, no extras". Bindings stay
client-level and still apply under a lane block. `cw lane ls` iterates
`client.effective_lanes`, which synthesizes `LaneConfig(name=DEFAULT_LANE)`
when no lanes are declared; a synthetic lane has no block and falls back to
the client block.

**Validation.** Config load checks structure only: an unknown key, a blank
entry or a duplicate entry fails. It does not check that a server is declared
in any backend config, and it reads no home-directory file.

**Ceiling.** The profile is a ceiling, never a grant: it only ever narrows
what a worker loads. Codex reviewer turns inherit their MCP settings from Codex.
Worker profiles do not change them.

**Compatibility.** An older cw rejects the `worker_profile` key
(`extra="forbid"`), so roll the cw upgrade out before adding the block.
`cw lane set` is unchanged: it still writes only `max_parallel` and
`attempt_ceiling`, refuses `worker_profile`, and leaves an existing block
alone.

A "worker profile" is unrelated to codex `--profile`.

#### What a profiled spawn does

cw adds three arguments to the `claude --bg` call of a claude-native worker:
`--mcp-config=<state dir>/worker-profile/<client>/<file>`,
`--strict-mcp-config` and `--settings={"outputStyle": "default"}`.
Interactive, orchestrator and lane-binding sessions are not changed. A plugin
that forces its own output style still applies it.

**Where definitions come from.** A server name is read from the local scope of
`~/.claude.json`, then an approved `.mcp.json` entry in the worker's directory,
then the user scope of `~/.claude.json`. A plugin's servers come from its
installed `.mcp.json` and are named `plugin:<plugin>:<server>`, where
`<plugin>` is the plugin id without its `@<marketplace>` suffix. A `.mcp.json`
server counts only when `~/.claude/settings.json` or the project's entry in
`~/.claude.json` approves it. A branch's own `.claude/settings.json` cannot
approve a server. A disabled server stays out. So does a plugin set to `false`
in the `.claude/settings.local.json` of the main checkout or of the worker's
directory. A `true` in a `settings.local.json` adds nothing. On a fresh daemon
spawn, cw replaces its own worker settings before resolving plugins. To keep
a plugin disabled across spawns, disable it in the main checkout. When
`~/.claude/settings.json` or the worker's `.claude/settings.json` cannot be
read or parsed, a plugin that neither file names stays out.

**Unresolved names.** A name with no usable definition is left out and
reported once per spawn, with the reason. Examples are a disabled or
unapproved server, a plugin that is not installed, and claude.ai connectors,
which have no definition cw can copy. If the bound `tickets` server cannot be
resolved, cw skips MCP and output style narrowing and reports `profile not applied: tickets
unresolved`. MCP and output style stay at their unprofiled defaults. The same
happens when the client has no `bindings.tickets` and the project tracker
(`tracking.primary.system`) is unset or is not `github-issues`, when
`bindings.tickets.mcp` has no `claude-native` entry, when cw cannot write the
config file, when a managed MCP config is present, or when `CLAUDE_CONFIG_DIR`
is set. A profiled spawn never fails or parks because of the profile. The
report is a warning in the cw log. `cw doctor` shows the same text on the
lane's `harness-capabilities` row, checked from the main checkout; it writes
no file, so it never reports a write failure.

**The config file.** cw copies the resolved definitions, which can hold tokens
and headers, into one file per scope under the cw state directory:
`worker-profile/<client>/client.mcp.json` for the client's block and
`worker-profile/<client>/lane.<lane>.mcp.json` for a lane's own block
(`<lane>` percent-encoded), with mode 0600 in a 0700 directory. Each narrowed
spawn replaces it. Concurrent spawns sharing a scope can read the last
writer's definitions when their branches differ. Give lanes with different
definitions separate profile blocks. The file stays behind when a client opts out.
Delete it by hand once all workers have finished.

**Limits.** Skill and plugin settings apply independently. A subagent definition
that names an MCP server by string does not get that server under
`--strict-mcp-config`.

#### Skill listing

**Plugins.** Opting in turns off each installed or settings-listed plugin that no bound role names as its `plugin_id` and that `extra_plugins` does not list. The plugin's hooks, MCP servers, agents and LSP servers go off with its skills. To keep a plugin, add its full `name@marketplace` id to `extra_plugins`; that never enables a plugin you disabled yourself. Listing an MCP server (a `server:` binding or `extra_mcp_servers`) does not keep the plugin that supplies it: the server is switched off with the plugin unless the plugin id is listed too. Plugins synced from claude.ai are blocked as a group and cannot be kept. cw's own worker hooks live in the worker's `settings.local.json` and stay.

Each narrowed spawn logs the plugin ids it turns off at INFO (visible with `cw -v`), marking `(hooks)` those whose installed directory has `hooks/hooks.json` or a `hooks` key in `.claude-plugin/plugin.json`. A `cw dev-queue serve --supervised` loop does not forward `-v`, so its spawns do not log this line; read the `false` entries under `enabledPlugins` in the worker's `.claude/settings.local.json` instead.

**Skills.** The spawn sets `disableBundledSkills` to true and `syncClaudeAiSkills` and `syncClaudeAiPlugins` to false, and writes a `skillOverrides` map and an `enabledPlugins` map of `false` entries. Each user-level skill or command (under `~/.claude/skills` or `~/.claude/commands`) is set `off`, except the names the pipeline invokes: `user-invocable-only` for the prompt-invoked stage and address-review skills (`/name` still works), and `name-only` for `prep-pr`, `review` and `auto-dev-intake` (listed bare, so the Skill tool still reaches them). A repo-owned skill or command is never overridden; the repo copy wins. Your own `skillOverrides` entries are carried. cw never loosens a value you set: where you set a stricter value, that value stays. The effect: a user-level skill named in your own instructions or in a `cw spawn` prompt no longer resolves unless it is one of the names above or lives in the repo.

The spawn stays fail-open. If an operator settings file or the plugin registry cannot be read or has an unrecognized shape, the spawn proceeds without narrowing skills or plugins and logs a WARNING naming the file and the reason. `cw doctor` reports the same failed read in the `harness-capabilities` row. Narrowing applies only to a claude-native worker in a linked git worktree; the main checkout, orchestrator sessions and the planner are not narrowed. The change takes effect on the next spawn; a respawn after you opt out removes the keys.

### Context narrowing

Each harness declares two fields on its capability declaration (`cw schema show
harness-capabilities`), and both are closed `ContextNarrowing` values:

| Harness | `mcp_context_narrowing` | `skill_context_narrowing` |
|---|---|---|
| claude-native | `narrowable` | `narrowable` |
| codex | `none` | `none` |
| opencode | `none` | `none` |

`narrowable` means the harness can restrict what a session loads. `inherent`
means it already loads less than any profile could allow. `none` means it cannot restrict it. These
fields declare ability only, and no gate reads them. P3 (#4106) applies the
MCP half of a profile at claude-native spawn; P4 (#4107) adds the skill half.

### Outbox drain

`outbox` (RFC 0019 O2, #3706; MCP courier O2b, ADR-0023) controls the drain that
posts a client's outbox entries to its tickets tracker, through `gh` for a
`cli: gh` binding or through one agent turn per entry (1 to 3 turns, up to 300 s
each) for a codex MCP realization:

```yaml
outbox:
  enabled: true            # default
  max_entries_per_run: 20  # default; 1 to 100
```

- `enabled: false` stops the dispatch tick from launching a drain for the
  client and from emitting `outbox.*` events. It does not block `enqueue`: a
  producer may still enqueue and the entry waits. A plain
  `cw outbox drain -c <client>` on a disabled client is refused (exit 1);
  `cw outbox drain -c <client> --force` drains it anyway. With `-c` omitted, a
  disabled client is skipped with a note on stderr.
- "Disabled" is not "binding absent". An enabled client whose
  `bindings.tickets` is absent, or has neither `cli: gh` nor a codex MCP
  realization, still gets a drain, which
  returns its entries to `pending` with reason `binding_unreachable` and emits
  `outbox.entry_pending` (once per entry per episode).
- `max_entries_per_run` bounds the entries one run claims. `cw outbox drain
  --limit N` overrides it for that run, with the same 1 to 100 bounds.

The operator procedure (exit codes, held entries, markers, logs) is in
[`docs/dispatch-runbook.md`](../docs/dispatch-runbook.md#outbox-drain).

### Epic size ceiling

`epic` (RFC 0020 B1, #3783) optionally caps how large an epic base may grow
before `cw dev-queue add --base` will enqueue onto it:

```yaml
clients:
  acme:
    epic:
      max_diff_lines: 400
    merge_gate_ignore_paths:
      - uv.lock
```

The ceiling is checked only at `cw dev-queue add --base`, never by the dispatch
tick (D-5). It measures the changed lines (additions plus deletions) of the
three-dot diff from the default branch to the base, excluding every
`merge_gate_ignore_paths` entry, and refuses when the count is strictly above
`max_diff_lines`. An unset value means no refusal and no git call. A base that
cannot be measured is refused when the ceiling is set.

`cw doctor` reports the same measure for each live epic base as an advisory
`epic-base/<client>/<branch>` line, and warns when the base is over the ceiling.
The doctor only reports: refusal stays enqueue-only and the dispatch tick never
reads the ceiling.

Downgrade warning: an older cw validates `ClientConfig` with `extra="forbid"`
and rejects the `epic:` key outright. Remove the key before pinning an older
cw.

## Session Purposes

Each client can have sessions for different purposes:

| Purpose | Description |
|---------|-------------|
| `impl` | Implementation — writing features, fixing bugs |
| `orchestrate` | Stamped on the session created by `cw orchestrate start` / `cw orchestrator-start` |
| `fix` | Stamped on a fix-agent session the REVIEW stage's fix loop dispatches |
| `plan`, `review`, `finalize` | Stamped on codex stage sessions (#3054) |

A purpose is a static spawn-time label; it is not the pipeline `stage`. The
interactive session surface was removed (RFC 0013, #2130), so the retired client
key for auto-started session purposes is ignored with a log notice naming the
client and the key; delete it from `clients.yaml`. Persisted `idea` and `debt`
sessions are coerced to `impl` on load.

### Downgrading to a pre-#3054 build

The `CwState` schema was version `19` at #3054, is `20` from #3063 (RFC 0018
C4, `Session.usage`) and is `21` from #2130 (retired `idea`/`debt` purposes
coerced to `impl` on first load); a pre-#3054 build cannot parse the new `plan`,
`review` or `finalize` enum values. Before downgrading, stop
the dispatch loop and run this gate from the #3054 (or newer) checkout. It is
versioned and fail-closed: it requires `schema_version == 21`, refuses the
downgrade if any new-purpose session is non-terminal or still bound to a
dev-queue row, writes a timestamped JSONL archive, and preserves a complete
copy of the original `sessions.json` before rewriting it.

```bash
uv run python - <<'PY'
import json
import shutil
import time

from cw.config import load_state, save_state, sessions_lock, state_dir, state_file
from cw.dev_queue import load_dev_queue
from cw.reconcile import ticket_id_for_session

EXPECTED_STATE_SCHEMA = 21
NEW_PURPOSES = {"plan", "review", "finalize"}
TERMINAL_STATUSES = {"completed", "timed_out"}

with sessions_lock():
    path = state_file()
    if not path.exists():
        print("No sessions.json; downgrade gate passed.")
        raise SystemExit(0)

    raw = json.loads(path.read_text())
    if raw.get("schema_version") != EXPECTED_STATE_SCHEMA:
        raise SystemExit(
            f"Refusing downgrade: expected sessions.json schema_version "
            f"{EXPECTED_STATE_SCHEMA}, got {raw.get('schema_version')!r}."
        )
    raw_sessions = raw.get("sessions")
    if not isinstance(raw_sessions, list):
        raise SystemExit("Refusing downgrade: sessions is not a list.")

    queue = load_dev_queue()
    bound_ids = {row.session_id for row in queue.tasks if row.session_id}
    live_keys = {(row.client, row.ticket_id) for row in queue.tasks}
    blocked = []
    eligible_ids = set()
    eligible_raw = []
    for session in raw_sessions:
        if not isinstance(session, dict) or session.get("purpose") not in NEW_PURPOSES:
            continue
        session_id = session.get("id", "<missing>")
        ticket_id = ticket_id_for_session(session.get("name", ""))
        bound = session.get("id") in bound_ids or (
            session.get("client"), ticket_id
        ) in live_keys
        if session.get("status") not in TERMINAL_STATUSES or bound:
            blocked.append(session_id)
            continue
        eligible_ids.add(session["id"])
        eligible_raw.append(session)

    if blocked:
        raise SystemExit(
            "Refusing downgrade: new-purpose sessions are not all terminal and "
            f"unbound: {', '.join(map(str, blocked))}. Finish/release those "
            "sessions and rerun this gate."
        )

    stamp = time.time_ns()
    backup = path.with_name(f"sessions.json.codex-3054-before-downgrade.{stamp}.bak")
    archive = state_dir() / f"sessions.codex-3054.{stamp}.json"
    shutil.copy2(path, backup)
    archive.write_text("".join(json.dumps(s) + "\n" for s in eligible_raw))

    state = load_state()
    state.sessions = [s for s in state.sessions if s.id not in eligible_ids]
    save_state(state)
    print(f"Downgrade gate passed; archived {len(eligible_ids)} session(s) to {archive}")
    print(f"Backup: {backup}")
PY
```

Do not delete the printed backup or archive. After the gate succeeds, the
older build can read the rewritten `sessions.json`. If the conversion must be
undone, return to a #3054-or-newer checkout, stop its writers, set `BACKUP` to
the printed backup path, and run:

```bash
STATE=$(uv run python -c 'from cw.config import state_file; print(state_file())')
cp --preserve=all -- "$BACKUP" "$STATE"
```

The archived records are already included in that backup. If the gate refuses,
do not downgrade: resolve the listed sessions and rerun the same command.

## Modes

### Standard Mode

Point directly to a project directory:

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    default_branch: main
```

### Worktree Mode

For multi-branch workflows from a shared repository. Each session gets its own git worktree:

```yaml
clients:
  feature-work:
    repo_path: /home/user/projects/shared-repo
    branch: feature/my-feature
```

## Example Configurations

### Single Project

```yaml
clients:
  my-app:
    workspace_path: /home/user/projects/my-app
    default_branch: main
```

### Multiple Projects

```yaml
clients:
  frontend:
    workspace_path: /home/user/projects/frontend
    default_branch: main

  backend:
    workspace_path: /home/user/projects/backend
    default_branch: main
    notifications: true
```

### Custom Session Prompts

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    default_branch: main
    purpose_prompts:
      impl: |
        You are working on the backend API.
        Follow the patterns in src/api/.
      idea: |
        Brainstorm features for the next sprint.
        Focus on user experience improvements.
```

### Worktree Mode with Base Directory

```yaml
clients:
  feature-a:
    repo_path: /home/user/projects/monorepo
    branch: feature-a
    worktree_base: /home/user/worktrees
```

### Cost Control — Pin Worker Model

`worker_model` constrains the model used by autonomous workers (auto-dev,
dispatch, planner) without affecting your interactive sessions:

```yaml
clients:
  thrifty-project:
    workspace_path: /home/user/projects/thrifty-project
    default_branch: main
    # Workers run on Sonnet (cheaper than Opus) for auto-dev tasks.
    worker_model: claude-sonnet-5-5

  exploratory-project:
    workspace_path: /home/user/projects/exploratory-project
    default_branch: main
    # Workers pinned to Haiku — fast/cheap for simple debt tickets.
    worker_model: claude-haiku-4-5-20251001

  deep-project:
    workspace_path: /home/user/projects/deep-project
    default_branch: main
    # Opus 5.5 workers: cw forwards `--effort medium` by default; raise it here.
    worker_model: claude-opus-5-5
    worker_effort: high
```

Effort: `worker_effort` is forwarded as `--effort <level>` alongside `--model`.
The default applies to full model ids starting `claude-opus-5-5`, not aliases such as `opus`; set `worker_effort` explicitly for an alias.
An explicit level always forwards. `worker_effort: inherit` opts out and emits no flag, which is the way to keep the operator's effort on an Opus 5.5 pin. There is no per-stage effort override.

Scope: forwarded as `--model <id>` to `claude --bg` from both
`spawn_create_impl` (initial DAEMON spawn) and `resume_session` (worker
resume of a dead surface).

Claude background workers and orchestrators inherit Claude's permission mode.
An explicit `permission_mode` on a spawn call still wins. Normal launches do
not require accepting the bypass disclaimer. The isolated read-only Claude
reviewer retains its dedicated tool and permission restrictions.

OpenCode workers inherit approval settings. cw forwards `XDG_CONFIG_HOME`,
`OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR` and `OPENCODE_CONFIG_CONTENT`.
The version 1 runner still disables external plugins.

## Pipeline Configuration — Per-Stage Model Pinning

RFC 0005 adds a `pipeline:` block that lets you assign a different model to each
pipeline stage (PLAN, IMPL, REVIEW, FINALIZE) for a single client. The `model`
field is an opaque string — no validation; any value is forwarded as-is to
`claude --bg --model <value>`.

```yaml
clients:
  staged-project:
    workspace_path: /path/to/repo
    default_branch: main
    pipeline:
      executors:
        plan:   { backend: claude-native, model: claude-opus-4-8 }
        impl:   { backend: claude-native, model: claude-sonnet-5-5 }
        review: { backend: claude-native, model: claude-sonnet-5-5 }
```

`backend` defaults to `claude-native` and can be omitted.

- **`runtime_capabilities: list[str] = []` (#3790).** The runtime-capability slugs
  this stage's runner declares. REVIEW-only: a non-empty list on any other stage is
  refused at load. Slug grammar, the 64-character and 16-entry caps, and the
  sort-and-de-duplicate normalization are the same as for
  `review.engine.requires_runtime_capabilities`; see
  [Review Engine](#review-engine) for them and for the park a shortfall causes. A
  lane's `pipeline.executors` replace the client's wholesale, so a lane that
  declares its own REVIEW executor must list every capability itself. Operator-only:
  read from `clients.yaml`, never from the PR branch or `cw-engine.json`.

### review-monitor Opt-In (#3940)

`review_monitor_opt_in` decides whether review-monitor may enrol the PRs a
non-Claude FINALIZE stage ships. By default it may not: cw leads the PR body of a
codex FINALIZE PR with the whole line `<!-- cw-review-monitor: exclude -->`, and
review-monitor's automatic discovery (`discover` and the Step 0.6 fast-path)
skips a PR that carries it. review-monitor can invoke another model provider,
push to the PR branch and arm auto-merge, so parity with claude-native is an
explicit choice, not a default.

- **Field:** `pipeline.executors.finalize.review_monitor_opt_in: bool`, default
  `false`. With `true`, cw omits the marker for that stage's PRs.
- **Validation:** a strict boolean (`"yes"` or `1` fails config load). It is
  valid only on the `finalize` executor, and only with a non-`claude-native`
  backend: claude-native PRs are always eligible, so `true` there is a config
  error, as is `true` on any other stage. `backend` defaults to `claude-native`,
  so set it explicitly.
- **Resolution:** lane stage config, then client stage config, then the default.
  A lane's `finalize` block replaces the client's wholesale, so repeat
  `review_monitor_opt_in: true` on the lane.
- **Older cw:** a cw that predates the key rejects a config that sets it, so
  upgrade cw before setting it.
- **Not retroactive:** the marker is written when cw ships the PR, so an opt-in
  does not unmark PRs already shipped. An opted-in run never removes a marker.
  To keep one PR out, use `review_monitor.py drop <N> --repo <owner/repo>`
  (hand-deleting the marker is not lasting); to bring a dropped one back, use
  `register <N> ... --undrop`. See "review-monitor and non-Claude lanes (#3940)"
  in `docs/dispatch-runbook.md`.

```yaml
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: all-codex
        pipeline:
          executors:
            finalize:
              backend: codex
              review_monitor_opt_in: true
```

### Codex Reasoning Effort

`reasoning_effort` pins codex's `model_reasoning_effort` on a `backend: codex`
stage. cw emits `-c model_reasoning_effort=<value>` on every reviewer and
fix-cycle invocation, which overrides `~/.codex/config.toml`, so review depth no
longer depends on the operator's personal codex config.

- Accepted values: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`,
  `ultra`. Anything else fails config load.
- Not every model supports every level (see `~/.codex/models_cache.json`); an
  unsupported level fails at codex runtime, not at config load.
- Default `high` (#1711): a starting position, not a benchmarked optimum.
  An explicit `null` emits nothing, so codex's own configuration applies: the
  developer's `~/.codex/config.toml` value, or codex's built-in default.
- Codex backend only: explicitly setting a level on any other backend is a
  config error (the `high` default is simply unused there).
- Cost multiplies: the pin governs every codex call in a review, meaning each
  reviewer role and, with the fix loop enabled, every fix invocation and
  re-review (up to 5 cycles). Size `max`/`ultra` against that, not one pass.
- Like `model`, a lane's stage config replaces the client's stage config
  wholesale, so repeat `backend` and `model` on the lane. A lane that omits
  `reasoning_effort` gets `high`, not the client's value.

```yaml
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: default
        pipeline:
          executors:
            review:
              backend: codex
              model: gpt-5.6-luna
              reasoning_effort: max
```

### Codex reviewer settings

Review and confirm roles use the developer's Codex configuration (#4393).
Codex loads project instructions, hooks, MCP servers, plugins, memories and
subagents according to that configuration. Review the tools and hooks enabled
for unattended use. The checkout check cannot undo external side effects.
Dedicated tracker calls still restrict which servers they load.

cw supplies the role, diff, review policy and output schema. It requests JSON
events and ephemeral sessions, passes model and reasoning effort when set,
and keeps the [headless approval policy](#headless-approval-policy).
The reviewer evaluates the diff directly. There is no separate filesystem
probe or cached choice of review mode.

### Model Prices and Usage Accounting

Every codex stage turn (PLAN, the plan review stations, IMPL, FINALIZE, the
review roles and the fix loop) records its token usage into
`Session.usage` (#3063, RFC 0018 C4); `cw session show` prints a `usage:` line
and `--json` carries the whole record. `TicketTask.total_tokens` sums input plus
output tokens across the ticket's sessions. A turn that exits 0 but reports no
usage is not silently zero: the session records state `unavailable`, logs one
`usage_unavailable:` warning and appends a `usage_unavailable:` token to the
stage result's `friction_highlights`. Claude-native sessions also show
`start_context_tokens` and per-model and subagent lines in `cw session show`
(#4102), and `cw doctor` prints an advisory 7-day median per
`start-context/<client>/<lane>/<stage>` group.

`model_prices` is an optional, operator-supplied map on a stage config, keyed by
the exact `model` string, that turns those tokens into a dollar estimate. No
price table ships with cw, so the map is empty by default and a model with no
entry records tokens only (that is not the unavailable marker). Prices are USD
per million tokens:

- `input_usd_per_mtok`, `cached_input_usd_per_mtok` and `output_usd_per_mtok`
  are required and non-negative; keys must be non-empty and match `model`
  exactly (`gpt-x` does not match `gpt-x-mini`).
- `cached_input_tokens` is a subset of `input_tokens`: the estimate is
  `(max(input - cached, 0) x input_price + cached x cached_price + output x
  output_price) / 1e6`. Reasoning tokens are a subset of output and add
  nothing; `cache_write_input_tokens` is recorded but never priced.
- The estimate lands in `Session.cost_breakdown`, keyed by the configured model
  string, never in `Session.cost_usd` (which stays the producer's own figure).
  `TicketTask.total_cost_usd` adds the breakdown only for a session whose
  `cost_usd` is absent, so a session is never double-counted.
- A model gets a dollar figure only when every recorded turn for it reported
  input, cached input and output; otherwise it has tokens only.
- Like `model`, a lane's stage config replaces the client's wholesale, so repeat
  `model_prices` on the lane.

```yaml
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: default
        pipeline:
          executors:
            review:
              backend: codex
              model: gpt-5.6-luna
              model_prices:
                gpt-5.6-luna:
                  input_usd_per_mtok: 1.25
                  cached_input_usd_per_mtok: 0.125
                  output_usd_per_mtok: 10.0
```

The prices above are illustrative, not cw's claim about any model's price.
opencode sessions record the `unavailable` state with reason
`backend_output_unpinned` (no pinned output shape for the backend; see #3552),
so a price map has nothing to price there.

`cw usage-report` sums that usage into a per-model and per-stage report; a model
with no `model_prices` entry shows tokens only (`no price`), never `$0.00`.

### Codex Sandbox (inherited)

cw passes no `--sandbox` to codex (#4253, RFC 0024 S2). The developer's codex
configuration, including a repository's `.codex/config.toml`, decides the
sandbox for every codex role: reviewer roles, the fix loop, PLAN and its review
stations, IMPL, FINALIZE and tracker IO. If the project
is untrusted, or no `sandbox_mode` is configured, codex applies its own default
sandbox.

- Read-only roles are told "Do not write; cw verifies and refuses any change."
  cw's read-only guard (#4249) snapshots the checkout before and after each
  such turn and refuses a write; it does not see writes outside the checkout.
- IMPL and fix turns edit files, so the sandbox codex selects must allow
  writing the worktree. Set `sandbox_mode` in your codex configuration before
  upgrading if codex's default would not.
- The one-turn engine turn (#4332) is the exception among the read-only roles:
  the skill must write `.cw/review-engine/<round-id>/summary.json`, so a
  read-only sandbox blocks that write and the round ends as `engine_no_summary`.
  Set a writable `sandbox_mode` for a codex lane that runs a manifest-less
  engine.
- The removed stage keys `reviewer_sandbox_mode` and `fix_sandbox_mode` fail
  config load, at client and lane level, with a message naming the removal.
  Delete them from `clients.yaml`.
- Network access is not controlled by cw.

#### Headless approval policy

All Codex turns use Codex's own approval and sandbox settings, including
probes and tracker calls. For unattended execution, review the host's
escalation behavior. An automatic reviewer may grant access outside the
sandbox. A request requiring a human may block or fail.
See the [dispatch runbook](../docs/dispatch-runbook.md#worker-approvals).

Each `backend` here corresponds to a harvest-authority mechanism documented in
[`docs/headless-contract.md` §11](../docs/headless-contract.md#11-result-publishing-harvest-authority-rfc-0012)
— `claude-native` harvests via the Stop hook (`stop_hook_harvest`), `codex`
harvests via its supervised-child executor (`executor_direct`), and `opencode`
via the dead-process harvest (`git_synthesis`) — for how each backend's end state ultimately reaches
`Session.last_result`.

### 4-Level Precedence (highest to lowest)

- **Lane stage model** — `lanes[].pipeline.executors[stage].model`
- **Client stage model** — `pipeline.executors[stage].model`
- **`client.worker_model`** — client-level model fallback
- **Operator logged-in default** — no `--model` flag emitted; inherits the
  operator's active model

Resolution rule: `stage_config.model or client.worker_model`. The effort flag (`worker_effort`, #2350) is resolved against this effective model, so a stage model override changes the default too. If the stage has
no model configured (`null`) it falls through to `worker_model`. If neither is
set, no `--model` flag is emitted and the worker inherits the operator default.

### Lane Pipeline Stage-List Override (#2216)

A lane's `pipeline.stages` list is a **wholesale replacement**, not a merge —
2-level precedence, unlike the 4-level `executors[stage].model` precedence
above:

- **Lane stage list** — `lanes[].pipeline.stages`, when the lane declares a
  `pipeline` block with a non-default `stages` list.
- **Client stage list** — `pipeline.stages` (default
  `[plan, impl, review, finalize]`).

There is no partial merge: a lane declaring `stages` replaces the client's
list entirely rather than adding to or overriding individual entries.

This resolution (`resolve_pipeline_stages`) now governs **every** stage
operation for a ticket in that lane, not just per-stage executor/model
selection — `add`, `approve`, `requeue`, dispatch's next-stage routing, and
sentinel stage-position classification (the walk that decides whether a
worker's reported stage is earlier/same/later than the task's own stage) all
resolve through the lane's pipeline before falling back to the client
default. `dispatch/claim.py`'s existing IMPL auto-bypass gate and claim path
already resolved this way (#1286); this ticket closed the remaining lane-blind
call sites.

**Consequence:** a lane whose `pipeline.stages` omits or reorders a stage
makes that stage unreachable or inadmissible via any of the above for
tickets in that lane, even when the client's own default pipeline includes
it. `approve` and `requeue` refuse with a `CwError` naming the lane and its
resolved stages when a target stage isn't in that resolved list — they never
silently fall back to the client default.

### Plan Scope Drift Recovery Backends (#4042)

`cw dev-queue recover-plan-scope-drift` adds **no configuration key**. Which
action it offers follows the row's resolved lane pipeline, read when `show` runs
and again when the command and the claim gate run:

- `--action replan` needs a `plan` stage before `impl`, on a backend that runs
  both plan review stations: `claude-native` or `codex`. A lane without such a
  stage refuses `stage_unavailable`; `opencode` and any other backend refuse
  `backend_unsupported`.
- `--action retry-original-plan` needs an `impl` backend that checks the retry
  boundary before it writes: `claude-native` or `codex`.

A lane changed after a recovery parks the row at its next claim with the same
code, until the stage is restored and the row requeued. cw never changes a
lane's backend itself. See `docs/dispatch-runbook.md`, "Plan scope drift
recovery (#4042)".

### All-codex lane (RFC 0018 D1, #3064)

A lane whose stages all run on the `codex` backend (plan, impl, review and
finalize, each in `CODEX_SUPPORTED_STAGES`) is an all-codex lane. Every stage
runs in codex, so no Claude executor runs the ticket. Set it on the lane:

```yaml
lanes:
  - name: all-codex
    pipeline:
      executors:
        plan:     { backend: codex }
        impl:     { backend: codex }
        review:   { backend: codex }
        finalize: { backend: codex }
```

**The confirm default still reaches Claude.** In clean mode
(`review.convergence: clean`) with `review.confirm_backend` unset, the
independent confirm round defaults to `claude -p`. The lane therefore needs the
`claude` binary on `PATH` and a Claude login. A missing binary parks the ticket
`confirm_backend_unavailable` (uncharged), not skipped. In blocking mode there is
no confirm round, so the lane needs no Claude executor at all.

**Claude-free opt-outs** for a clean all-codex lane:

- `review.confirm_backend: none`: no confirm round runs. The lane is Claude-free
  and forfeits the independent round. The ledger converges on the codex loop
  alone, and the sentinel records `none`.
- `review.confirm_backend: codex`: the confirm round stays on codex. The lane is
  Claude-free but not independent of the loop, and the sentinel records it as
  not independent.

**Doctor.** In clean mode with REVIEW present and `confirm_backend` unset, the
lane's `review-convergence/<client>/<lane>` row is `[WARN]`, naming the
`claude` binary dependency and the two opt-outs above. An explicit
`confirm_backend` gives no warning. Blocking mode emits no `review-convergence`
row. Before RFC 0019 H2b (#3744) this was the separate
`all-codex-lane/<client>/<lane>` check, now retired.

**Tracker MCP.** GitHub is reached through `gh` and needs nothing more. A
non-GitHub tracker (Linear or another MCP-backed tracker) needs the codex-side
MCP server installed, enabled, configured and authenticated for the codex
backend. Declare its server name under `bindings.tickets.mcp.codex.server`
(the deprecated `tracker_mcp_gate.servers.codex` still migrates). The report
for it is the lane's `harness-capabilities/<client>/<lane>/codex` row (the
retired `tracker-mcp/<client>/<lane>/codex` before #3744). Daemon-only tracker writes
go through the outbox (RFC 0019 O3, #3707): codex comments are enqueued and the
drain delivers them. The retired tracker-IO agent turn is described in
`docs/dispatch-runbook.md` under "Tracker-IO turn (#3057, RFC 0018 A2)".

**Smoke probe.** An opt-in operator probe runs one codex create and resume, and
the MCP load check, outside default CI. See `docs/codex-live-session-smoke.md`.

### Recommended Per-Stage Defaults

Recommended models per stage:
- **plan/impl/review**: `claude-sonnet-5-5`
- **finalize**: `claude-haiku-5-5`

**Cost Rationale**:
- `haiku` is cheaper than `sonnet` ($0.25/$1.25 vs $3/$15 per 1M tokens (input/output)).
- `finalize` is mostly mechanical and can handle the reduced quality of `haiku`.

**Watch-finalize-on-haiku caveat**:
- PR-description synthesis, merge-gate adjudication, CI-failure triage are unhappy-path risks.
- Bump to `sonnet` if quality degrades.

**Intake Note**:
- No separate `intake` executor stage — intake (Stage 0) runs within the PLAN session.
- Dedicated cheap-intake tracked as #895.

### Codex Fix-Loop Gate (#1465)

`CodexExecutor.spawn`'s Step 3 (`review` stage, `backend: codex`) delegates to
`run_review_with_fix_loop`, which runs a bounded, autonomous fix-cycle loop
(codex writes to the worktree and commits) whenever cycle 0's review blocks on
a MUST_FIX finding. The lane-scoped `codex_fix_loop_enabled` gates that loop
(#1553; see the `lanes` field above), falling through to the global
`default_codex_fix_loop_enabled` in `orchestrator.yaml` when the lane sets no
override. The lane value has three states: `true` (the lane opts in), `false`
(the lane opts out, even against a global `true`; #2541), and `null` / unset
(defer to the global). An explicit lane value always wins over the global. The
global defaults to `false` as a fail-safe: turning on `review:
{backend: codex}` should not implicitly grant codex the ability to commit
fixes to the worktree on its own. With the gate off, a blocking cycle-0
review parks on `CODEX_MUST_FIX_FINDINGS` immediately — the pre-#1392
park-on-MUST_FIX behavior — with zero fix cycles attempted.

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    lanes:
      - name: codex-trial
        codex_fix_loop_enabled: true
```

```yaml
# orchestrator.yaml — flip the loop on for every lane that sets no override
default_codex_fix_loop_enabled: true
```

A lane can opt out of that global default (#2541):

```yaml
# orchestrator.yaml
default_codex_fix_loop_enabled: true
```

```yaml
# clients.yaml lane
- name: incident-repo
  codex_fix_loop_enabled: false   # never run the codex fix pass here
```

With the lane opted out, no fix pass runs for tickets in that lane, and a blocking cycle-0 review parks
on `CODEX_MUST_FIX_FINDINGS`. Before #2541 this value failed validation at
config load; existing configs are unaffected. The reap and orphan gates in
`reconcile` follow the same resolver, so an opted-out lane counts as
fix-loop-off there too.

**cw doctor visibility (#2542):** `cw doctor` lists each lane whose review
executor is codex as `codex-fix-loop/<client>/<lane>`, with the effective
state and its source: the lane's `codex_fix_loop_enabled` (`lane`) or
`default_codex_fix_loop_enabled` in `orchestrator.yaml` (`global default`). It
resolves through the same resolver the runtime uses, marks `[WARN]` only when
the loop is on (the exit code is unchanged), and never writes
`orchestrator.yaml`.

**cw doctor visibility for clean mode (#2797):** for a client on
`review.convergence: clean`, `cw doctor` lists every lane as
`review-convergence/<client>/<lane>` with the lane's effective REVIEW backend.
`[OK]` names the backend that writes the convergence ledger (claude-native,
codex or opencode), the resolved confirm backend and `max_cycles`; an opencode
lane with `confirm_backend` unset also carries the default-on Claude egress
note (#2806). `[FAIL]` marks a lane whose REVIEW backend is an
unrecognized backend string that dispatch cannot resolve at all (the removed
`local` backend no longer loads, #3995). A `[FAIL]`
makes `cw doctor` exit non-zero. `[WARN]` marks a lane whose
`pipeline.stages` omits `review`, so nothing writes the ledger. Blocking
clients are not listed.

**Operator callout (#1553 migration):** `ClientConfig.codex_fix_loop_enabled`
no longer exists — the gate moved to the lane-scoped
`LaneConfig.codex_fix_loop_enabled` shown above, with
`OrchestratorConfig.default_codex_fix_loop_enabled` as the global fallback.
Delete any `codex_fix_loop_enabled: <bool>` line set directly on a client
block in `~/.config/cw/clients.yaml` — not a repo file, so this change does
not touch it automatically. A client whose value was already `false` (the
prior schema default, and also `default_codex_fix_loop_enabled`'s default)
needs no lane entry — deleting the line is a no-op change in effective
behavior. A client that relied on `codex_fix_loop_enabled: true` must move
it onto the relevant lane instead, per the first `yaml` block above.

**Cost posture for metered plans:** each selected reviewer role costs one
codex invocation per review pass (`_select_reviewer_roles` picks at most 4
roles on a small-tier pass — Code Quality, SysAdmin, Data Safety, Product
Manager — and at most 9 on a large-tier pass, adding Architecture, Test,
Performance, API Contract Validator, and Deployment). With the fix loop
enabled, a ticket that blocks on cycle 0 runs up to 5 more cycles, each one
fix invocation plus another re-review pass, on top of the cycle-0
review: `6 × review_pass_size + 5` codex calls in the worst case — **29 calls
for a small-tier ticket, 59 for a large-tier ticket** — before the loop gives
up. On a metered GPT plan (e.g. a $20/mo trial), that is the number to check
against remaining quota before enabling the loop.

**Recommended posture:** for operators on a metered codex/GPT plan, leave
the global `default_codex_fix_loop_enabled: false`. That is already the schema
default (the lane-level `LaneConfig.codex_fix_loop_enabled` defaults to `null`,
deferring to the global), but the recommendation here is about invocation cost, not just
accidental-commit safety — with the gate off, a blocking cycle-0 review
parks on `CODEX_MUST_FIX_FINDINGS` at 1× review_pass_size codex calls
instead of up to `6 × review_pass_size + 5`.
Only enable the loop once the worst-case call count above has been checked
against the plan's remaining quota for the billing period.

**Design option, not implemented:** a per-lane cap on codex invocations per
ticket (e.g. a hypothetical `codex_invocation_ceiling` on the lane config)
could hard-stop the fix loop before it reaches the worst case above,
independent of `_MAX_FIX_CYCLES`. No such field exists today — this is
flagged as a possible follow-up, not a commitment.

### Codex Fix-Loop Guards (#2633)

The fix loop above runs a write-capable `codex exec` pass per cycle and commits
what it changes. #2633 adds guards that stop a cycle from building something the
operator did not plan or ruled out, and from committing work it did not do. Every
guard parks the cycle **uncommitted** and reports; none reverts a commit.

**Knobs**

- `codex_fix_loop_stall_cycles` (`orchestrator.yaml`, default `1`, `ge=1`): how
  many consecutive cycles that resolve none of the original (cycle-0) findings,
  once the loop's cumulative net lines added pass the divergence guard's size
  threshold, trip `fix_loop_diverging`. A cycle also counts as stalled when its
  resolved originals are offset by new findings attributed to the loop's own
  code (they cite a symbol the loop added, or point at lines it added; #2665);
  no new knob, and the divergence switch is unchanged. The default used to be `2`. A lane can override it with
  `codex_fix_loop_stall_cycles: <int>` in `clients.yaml` (`null` defers to the
  global); set a lane to `2` to restore the old tolerance.
- `codex_fix_loop_growth_budget_lines` (`orchestrator.yaml`, default `40`,
  `ge=1`): net non-test source lines one cycle may add **per open MUST_FIX
  finding** (at least one) before the growth guard parks it. No lane override.
- `codex_fix_loop_cumulative_growth_budget_lines` (`orchestrator.yaml`, default
  `40`, `ge=1`, #2648): net non-test source lines the whole fix loop may add
  across all its cycles **per originally-found (cycle-0) finding** (at least
  one), measured from the commit the loop started on. No lane override. It
  defaults to the per-cycle value, so a loop that reaches +41 net lines across
  several small cycles (one original finding) now parks where it previously did
  not; this is intended. To allow more, raise this key; to turn it off for a
  lane, set `codex_fix_loop_growth_guard_enabled: false` on that lane. Under
  `review.convergence: clean` one run can call the loop several times (a dirty
  Claude confirm re-enters it, #2807), so there the budget is anchored at the
  run's first loop and spans every re-entry (#2816): the start commit is the
  first loop's, and the finding count is every loop's originally-found findings
  plus the Claude seeds, each counted once. Blocking mode keeps the per-loop
  anchor.
- `codex_fix_loop_growth_guard_enabled` (`orchestrator.yaml`, default `true`):
  switch for the heuristic guards. A lane can override it in either direction
  with `codex_fix_loop_growth_guard_enabled: true|false` in `clients.yaml`
  (`null` defers to the global). The divergence guard's size threshold is
  relative to the original finding's anchor when every original finding has a
  line anchor (#2666); this switch also turns that relative term off.

```yaml
# orchestrator.yaml
codex_fix_loop_stall_cycles: 1
codex_fix_loop_growth_budget_lines: 40
codex_fix_loop_cumulative_growth_budget_lines: 40
codex_fix_loop_growth_guard_enabled: true
```

```yaml
# clients.yaml — one lane keeps the old two-cycle stall tolerance and turns the
# heuristic growth guards off
lanes:
  - name: refactor
    codex_fix_loop_stall_cycles: 2
    codex_fix_loop_growth_guard_enabled: false
```

**What the guards do**

- **Clean-start refusal** (`codex_fix_dirty_start`, always on). A cycle starts
  only from a clean worktree. Before anything is staged, cw checks for unmerged
  index entries, `MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REVERT_HEAD` and any
  `git status --porcelain` entry (cw's own untracked review-verdict artifacts
  under `.claude/` are tolerated). If any is present, no fix invocation runs and
  the park lists what was found and the command that ends that operation
  (`git merge --abort`, `git cherry-pick --abort`, `git revert --abort`). The
  hint never advises `git reset --hard`, because cw cannot say what that would
  lose from work that predates the cycle, and this refusal never snapshots or
  restores anything (#2967). The orchestrator cleans the tree,
  then requeues REVIEW. It discards only after `git -C <worktree> log
  origin/<branch>..HEAD`, `git -C <worktree> status --porcelain
  --untracked-files=all` and `git -C <worktree> diff HEAD` show the changes are
  duplicates of landed work or junk; otherwise it commits and pushes them.
- **Staged-set guard** (`codex_fix_scope_drift`, always on). A cycle commits and
  pushes only the paths it was measured to touch, measured against the tree the
  cycle started from. If the staged set differs (an extra staged path, or the fix
  invocation committed on its own), the cycle parks uncommitted.
- **Growth guard** (`codex_fix_growth_budget_exceeded`, only when the plan has a
  `## Files Modified` manifest). Parks a cycle that, inside an allowed file, adds
  a new lock, an on-disk state-file literal, a `*_PATH`/`*_FILE`/`*_DIR`
  constant, more than 3 top-level `def`/`class` definitions, or more net
  non-test source lines than the budget. An open finding whose `suggested_fix`
  explicitly asks for a lock or a state file justifies that kind. It also parks
  a cycle that adds a reader, parser or snapshot `def` while an open finding says
  that code duplicates a named function already in the source (the
  duplicate-reader signal, #2667); the park names the existing function. Tests and prose
  are never counted. A loop-wide check (#2648) also parks a cycle when the net
  non-test source lines since the fix loop began (earlier cycles' commits plus
  this cycle) exceed `codex_fix_loop_cumulative_growth_budget_lines` per
  originally-found finding **and** this cycle itself adds net lines, so many
  small cycles cannot add up to what one large cycle may not. A cycle that
  shrinks the total is never parked for it.
- **Operator constraints** (`codex_fix_constraint_violation`). The newest comment
  carrying `<!-- auto-dev-preflight-resolutions -->` written by the operator
  login (agent-authored comments and pipeline-header comments never count; an
  unresolved login means no constraints) is rendered into the fix prompt as
  `## Binding Operator Constraints`. The orchestrator session posts as that
  login, so a resolutions comment it writes (without the
  `<!-- cw-agent-authored -->` marker) counts as operator-written; the
  mechanism is unchanged (ADR-0020), and for plan approvals the orchestrator
  queues the audit marker with `cw dev-queue approve --post-marker`. Sentences such as "do not add `foo_bar`" or
  "no new lock" become forbidden tokens or detector kinds, and a cycle that
  **introduces** one in non-test source (a new file at that path, a new
  identifier, or a net-new lock or state file) parks. Mentioning a token in
  documentation never parks, and a token the file already contained never parks
  an edit that merely touches it. Constraints are loaded once per run, so a
  comment posted while the loop runs applies from the next run.
- **Hook failures** (`codex_fix_hook_failed`, always on). A fix cycle whose commit
  is rejected by a git hook (after the one rewrite retry) gets one bounded repair
  turn (#2987) when the rejection is a content failure that names a changed file:
  the fix agent sees only the redacted hook output, and the commit is retried
  under the same scope, growth and fence guards. The repair turn is skipped for
  commit-msg hooks, secret scanners, missing or broken hook binaries, and output
  naming no changed file. A failed repair turn, or a commit rejected again after
  the repair, parks `codex_fix_hook_failed` with the hook id and exit code
  instead of an opaque `codex_error`, and the park says whether a repair turn
  ran. Hook output is never posted
  verbatim: at most the first 20 lines, capped at 1,000 characters and redacted;
  for secret scanners (gitleaks, detect-secrets, trufflehog and similar) only the
  name and exit code. The full output is in `.cw/codex_driver.log` in the cycle
  worktree, and the park text says so.
- **Post-fix quality gates** (`codex_fix_gate_failed`, always on, #3056). Before a
  fix cycle that changed files is committed, the repo's quality gates run on its
  changes. The gate list comes from `prep_pr_state.py detect-gates`, resolved the
  way `/prep-pr` Step 2 does (`.claude/scripts/`, then `scripts/` in the
  worktree, then `~/.claude/scripts/`; the first file found wins and one without
  the `gate-timeout` subcommand is STALE). `detect-gates` and each gate's
  `gate-timeout` are read once per cycle, from the clean cycle-start worktree and
  before the fix turn, so the fix cannot change which gates run (it can still
  change what a gate command executes, such as the code under test). The gates
  run in order and fail fast, before the commit. A gate that exits non-zero,
  a gate that leaves the worktree changed, or a script that is missing, stale or
  failing parks `codex_fix_gate_failed` with the gate name, exit code and a
  redacted tail of its output; the edits are pinned under
  `refs/cw/refused-cycles/` as for the other guards. When no gates are detected
  the cycle proceeds, and the review result's `friction_highlights` carries
  `codex_fix_gates_none_detected` (with a WARNING naming the ticket, session and
  cycle). Gate output and per-gate summaries are logged at WARNING to
  `.cw/codex_driver.log` while the gate runs, because the detached job's root
  logger is WARNING. A gate (or detector) running past its ceiling only emits the
  `codex_fix.gate_slow` event; it is never killed. There is no config switch for
  running the gates: a client whose resolver chain misses parks every committing
  cycle until `prep_pr_state.py` is installed. A gate that fails red and declares an autofix
  (the `detect-gates` `autofix` field, else `quality_gates.autofix.<gate-name>`;
  see [Quality Gate Autofix](#quality-gate-autofix-quality_gatesautofix-3412))
  has the autofix run and the same gate re-checked (#3412); the cycle parks
  `codex_fix_gate_failed` only if the re-check still fails, with the original
  output. Ecosystem-default lint autofixes (`ruff check --fix`,
  `npm run lint -- --fix`) are adopted (#3421); an autofix may not delete or
  rename a path (#3427), and a revert that cannot restore the tree parks
  `codex_error` (#3423). Hook rewrite re-run (#3684): on the fix loop and the IMPL
  quality gates (#3686), a red gate that rewrote its own touched files (no
  autofix involved) is re-run once after the rewrite. Outcomes `rewrite_applied`,
  `rewrite_rejected_scope` and `rewrite_rejected_red` are logged; FINALIZE
  still parks such a gate, and adds a note naming the tracked files it
  rewrote (#3769). A gate can opt out of the acceptance per gate
  (see [Quality Gate Hook Rewrite](#quality-gate-hook-rewrite-quality_gatesaccept_hook_rewrite-3689), #3689).
- **Divergence report.** `fix_loop_diverging` now also lists findings the loop
  itself generated (a finding on lines added since the loop began, or a
  file-level finding on a file the loop created) so the operator can tell new
  debt from unresolved findings. The same list is in the
  `review.fix_loop_divergence_detected` event. The refusal never drops anything: the dirty state predates the cycle, so cw leaves it for the operator.

**What the switch covers.** `codex_fix_loop_growth_guard_enabled: false` turns off
the growth guard (per-cycle and cumulative net lines, definition count, lock,
state-file and path-constant detectors, and the duplicate-reader signal) and the forbidden-token and kind check. It also turns off the divergence guard's relative threshold (#2666). It does **not** turn off the
constraint section in the fix prompt, the clean-start refusal, the staged-set
guard, the scope fence, the revert guard, the sensitive-path guard, the
hook-failure park, or the divergence guard's absolute threshold and its stall
count. The stall count has its own knob, `codex_fix_loop_stall_cycles`.

**Recovery text and the refused-cycle ref (#2967).** A cycle that parks without committing (a growth, constraint, hook, a restorable scope drift, scope violation or revert-guard breach, a failed fix invocation, or a git error in the cycle's commit path) first pins its edits under `refs/cw/refused-cycles/<ticket>/cycle-<N>-<reason>-<UTC timestamp>`, a `git stash create` commit that `git stash apply <ref>` restores. The commit message carries a versioned provenance record (RFC 0024 D-I3, #4248; see `docs/events.md`, `codex_fix.cycle_preserved`); a ref pinned after the record could not be built or written carries none and reads as legacy. Only then does it run `git reset --hard HEAD`. A ref is pinned only when `git update-ref` succeeds. After that, an audit-event failure, a failed `git reset --hard HEAD`, a failed `HEAD` read or a failed clean re-check still keep the ref, and the park names the ref and the dirty paths. For an audit-event failure no reset is attempted, so the tree stays dirty with the ref kept. A git error before the ref exists (taking the restore lock, collecting the cycle's paths, `git stash create` failing or saving nothing, or `git update-ref`) pins nothing and resets nothing: the park says cw neither saved nor discarded the changes and names the dirty paths, and the edits stay in the worktree. For the lock, path-collection, `git stash create` (when it errors) and `git update-ref` failures the park also names a `Failed step:`; when `git stash create` saves nothing it names no step. The non-restorable staged-set mismatch (`codex_fix_scope_drift` with "Staged but not measured") is the exception: cw cannot tell which staged paths are the cycle's own work, so it pins nothing and leaves the tree dirty, and a requeue there parks `codex_fix_dirty_start`. Ignored files and untracked cw review artifacts are left alone; a tracked, modified review artifact is reverted in the worktree, and its content stays in the ref. The park's `recovery_hint` names the ref. A plain `cw dev-queue requeue` starts a clean cycle only when the park reports the changes saved and the worktree reset. When the park instead says cw neither saved nor discarded the changes, or could not reset the worktree, or is the staged-set `codex_fix_scope_drift` ("Staged but not measured"), the tree is still dirty and a requeue parks `codex_fix_dirty_start`: inspect and clean it first, using `git stash apply <ref>` when the park names a ref. On a cumulative growth park (#2648) only the current cycle is dropped; earlier cycles' commits stay on the branch. This supersedes the earlier "every guard parks uncommitted and reports; none auto-reverts" resolution for these exits.

**Restoring preserved edits (#4252, RFC 0024 I2).** A codex IMPL attempt on a ticket automatically re-applies the newest preserved `refs/cw/refused-cycles/<ticket>/` ref before its turn when that ref's provenance record matches the commit, base and plan and the refusal was a repairable gate failure. There is no config key: it is on for every codex IMPL, never applies to fix cycles, FINALIZE or repair rows, and the turn and every gate still run on the restored patch. See `docs/dispatch-runbook.md`, "Restoring preserved edits".

**Settled findings that come back reworded.** This ticket does not add fuzzy
suppression of paraphrased settled findings. The existing claim tier (#2210) can
be armed per lane for that: set `codex_claim_suppression_enabled: true` in
`orchestrator.yaml` and `codex_review_tiers: {claim_suppression: true}` on the
lane, keeping `disposition_drift_check_enabled` on (see
[Codex Claim-Match Suppression Gate](#codex-claim-match-suppression-gate-2210)).

### Codex Claim-Match Suppression Gate (#2210)

The codex review path carries a cross-round adjudication ledger (#1838): a
finding an operator settled with a `REVIEW-FINDING-DISPOSITIONS` marker is
suppressed mechanically on every later round. Its original identity is exact —
the file plus a digest of the verbatim summary, so only a byte-identical
re-raise matches — so a reviewer that re-raises the same defect in *different
words* slips past it and re-parks the ticket.

Neither tier applies a record that cannot account for itself. A disposition is
honoured only when it carries the full provenance set — the finding's
identity, an `actor`, a UTC `recorded_at`, a `reviewed_sha` and a non-empty
rationale — which in practice means it was produced by `cw review settle`, the
only supported producer. Hand-authoring the marker is unsupported; a record
short of that set is ignored and reported on the review comment. No
configuration turns this off.

A second, fuzzy **claim tier** matches a same-file MUST_FIX against a ledger
entry on shared code symbols plus content-word overlap. It is **off by
default** and takes two switches, both of which must be true:

```yaml
# ~/.claude-workspace/orchestrator.yaml
codex_claim_suppression_enabled: true
```

```yaml
# ~/.config/cw/clients.yaml
clients:
  - name: acme
    lanes:
      - name: impl
        codex_review_tiers:
          claim_suppression: true
```

Resolution is most-specific-wins down to a hardcoded-off floor: master switch →
the task's lane's `codex_review_tiers` → `false`. There is **no per-ticket
tier** — that would be a persisted dev-queue schema change. A lane that names
no tier lands on the floor, and a client with no declared lanes gets a
synthesised `default` lane carrying no tier map, so arming a lane means
declaring it first. Setting either switch back to `false` is the rollback; the
master switch is a kill switch no lane can override.

**Measure before arming.** Unlike the other default-off flags here, this one
does *not* go fully inert while off: for any ticket that has a ledger, the tier
still runs and records each finding it would have suppressed.

```bash
cw event tail --type review.finding_claim_shadowed --json
```

Read those events, judge each pair same-defect versus distinct-defect, and arm
a lane only after roughly 20 clean events on that lane with no distinct-defect
pair among them; one distinct-defect pair is a reason to tighten the thresholds
rather than to arm. `cw event tail` reads only the live inbox — auto-prune
*archives* older events to `events/inbox.<YYYY-MM-DD>.jsonl` under the events
directory, and those archives are deleted once they are older than
`event_archive_retention_days` (default 30). To keep a longer measurement
window, raise `event_inbox_retention_count` or `event_archive_retention_days`
before you start counting.

**Know what is settled, and be able to undo it.** Before arming a lane, read
the ledger the tier will be matching against:

```bash
cw review dispositions <ticket> --worktree <path>
```

That lists every record bound to the ticket with its outcome and, given a
worktree, whether the code it was settled against has moved since. A settle
you no longer stand behind is withdrawn by re-running `cw review settle` with
the SAME `file` and `summary` and `"outcome": "REVERSED"` (#2232) — the
newest-wins merge makes the withdrawal durable, and a reversed record matches
neither tier and is never shown to the reviewer as a decision. Both are
prerequisites, not niceties: a fuzzy tier that can suppress a finding you
cannot inspect or undo is exactly the failure ADR-0016 refuses.

**Drift-checking must be on to arm.** The claim tier refuses to run on a lane
whose `disposition_drift_check_enabled` resolves `false` — see
[Disposition Drift Check Gate](#disposition-drift-check-gate-2232) below.

The exact tier is unaffected by these switches in either direction. Accepted
trade-offs (the ledger is severity-blind) are recorded in ADR-0016; the
"entries never expire, no rollback" trade-off recorded there was closed by
#2232.

### Disposition Drift Check Gate (#2232)

The disposition ledger's identity is deliberately not evidence-anchored (that
is the memory loss #1838 exists to remove), so a suppression outlives the code
it was granted for. The drift check is what stops that from being silent: on
every review pass, a record that matches a finding is compared at its own
`reviewed_sha` against the sha being reviewed, for that finding's file. If the
file changed, the record is **not applied** for that pass — the finding keeps
blocking, the posted comment reports it under "Settled findings re-raised (the
code moved)", and a `review.finding_disposition_stale` event records it.

The ledger entry is **not expired**. It stays, and still applies on any pass
where its file has not moved. Re-settle it against the current code, or
withdraw it with `outcome: REVERSED`.

```yaml
# ~/.claude-workspace/orchestrator.yaml
disposition_drift_check_enabled: true   # default
```

```yaml
# ~/.config/cw/clients.yaml
clients:
  - name: acme
    lanes:
      - name: impl
        disposition_drift_check_enabled: false   # null/omitted = inherit
```

Resolution is lane-then-global: a non-null lane value wins in either
direction, otherwise the global. There is no master kill switch and no
hardcoded floor, unlike the claim tier above — this is a *check* presumed
wanted, not a *feature* presumed unwanted, so it defaults **on**.

Turning it off has a consequence. A lane whose drift check resolves `false`
**cannot arm the claim tier**: the review refuses with a `ClaimTierArmingError`
naming both settings, because a fuzzy suppression without drift protection is
the exact combination ADR-0016 calls out as failing invisibly. Either enable
the drift check or disable the claim tier for that lane.

The gate governs only the automatic check on the review path. `cw review
dispositions --worktree` always computes staleness, whatever the gate says —
an operator who turned it off to debug is the one who most needs the
diagnostic.

```bash
cw event tail --type review.finding_disposition_stale --json
```

### Per-Lane Attempt Ceiling (#1751)

The attempt ceiling parks a dev-queue row `BLOCKED_ON_USER` once its
`unproductive_attempts` counter reaches the cap, so a task that keeps dying
without producing work cannot be re-dispatched forever (#786, re-pointed at
`unproductive_attempts` by #1750). `attempt_ceiling` on a lane overrides that
cap for rows in that lane; a lane that sets no value falls through to
`global_attempt_ceiling` in `orchestrator.yaml`.

Precedence, highest to lowest:

1. `LaneConfig.attempt_ceiling` for the row's lane.
2. `OrchestratorConfig.global_attempt_ceiling` (default `10`).

Both the dispatch admission gate and the concierge's recovery recipes resolve
the ceiling through the same code path, so the concierge can never refuse to
requeue a row that dispatch would have happily claimed.

Human-input parks other than `plan_pending_approval`, operator-unavailable
`blocked` results and raw-`OSError` and missing-`claude`-binary spawn failures do not charge the counter
(#2695); `cw dev-queue requeue <T> -c <CLIENT> --reset-attempts` zeroes it to
clear an `attempt_cap_blocked` park, and `cw dev-queue tasks` shows it as
`u/ceiling`.

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    lanes:
      # A human-supervised lane (`signoff: operator` is the human's opt-in): the
      # human answers every park, so the human IS the rate limiter an
      # automated ceiling exists to be. Disable the cap.
      - name: codex-trial
        signoff: operator
        attempt_ceiling: false
      # An unattended lane that just needs more headroom than the global 10.
      - name: long-haul
        attempt_ceiling: 25
```

**`false` disables the ceiling — not `null`.** Unlike the plain on/off lane
overrides (e.g. `codex_fix_loop_enabled`, where `false` just means "off"), the
global here is a number, so `false` is the distinct "no ceiling" token and the
distinction is load-bearing:

- `attempt_ceiling: false` — this lane has no ceiling. Rows in it are never
  parked with `disposition: attempt_cap_blocked`, however high
  `unproductive_attempts` climbs.
- `attempt_ceiling: null` (or the key omitted) — this lane sets *no override*.
  It inherits `global_attempt_ceiling`, including any future change to that
  value. This is the same meaning `null` carries for `reap_policy`, `signoff`,
  `finalize_gate`, and `codex_fix_loop_enabled`.

"Inherit whatever the global becomes" and "never park on the ceiling" are
different intents, and YAML `null` cannot express both — a key that is absent
and a key explicitly set to `null` are indistinguishable once parsed.

Two values are rejected outright rather than reinterpreted, because `bool` is
an `int` subclass and each would otherwise be silently coerced into the
opposite of what an operator writing it means:

- `attempt_ceiling: 0` — reads as `false` (disabled), not "cap at zero".
- `attempt_ceiling: true` — reads as `1` (park after a single unproductive
  attempt), not "enabled".

Use a positive integer, `false`, or omit the key.

### Busy-Wait Guard (#1946)

`cw guard-busy-wait` is a `PreToolUse` hook wired into every DAEMON-spawned
worker's `.claude/settings.local.json` (alongside `cw guard-cwd`, on the same
`Bash` matcher). It blocks a Bash tool call — exit 2, with the reason fed back
to the agent on stderr — when the call is a busy-wait rather than work:

- a `while` or `until` loop that calls `pgrep` or `pidof` (#3029), in a
  foreground **or backgrounded** call,
- a bare `true` or `:` no-op,
- a bare `sleep N` with no follow-on work (`sleep 5 && ./run_tests.sh` passes),
- the same command repeated `busy_wait_guard_repeat_threshold` times inside a
  rolling `busy_wait_guard_window_seconds` window.

Why the no-op rules exist: Agent-tool spawns are asynchronous unconditionally,
so a worker that wants to "wait" for one has no blocking primitive and reaches
for a no-op poll loop instead (#1944 observed one headless review pass spending
173 of its 234 Bash calls on `true`). After ADR-0014 removed every kill timer,
the only automated stuck-worker signal left is the transcript-staleness
liveness sweep — and a poll loop keeps the transcript fresh, so the spinning
worker classifies as LIVE and `session.needs_attention` never fires. For that
async-spawn case the correct behavior is to end the turn; the spawn's
completion notification resumes it.

Why the process-scan rule exists (#3029): `pgrep` and `pidof` match every
process on the host, so a sibling worktree's identical test run keeps the loop
alive, and `pgrep -f` also matches the loop's own shell, whose command line
contains the pattern. The loop can therefore never exit, even with a single
worker, and the session strands. This guidance differs from the async-spawn
case: run a quality gate or a `git push` as a gate job (Worker Execution
Discipline rule 8), and any other command in the foreground; to wait on
something you started, wait on its own pid or exit-code file. The rule applies to backgrounded calls as well, and it is the one rule a
backgrounded call is not exempt from.

Still allowed: a one-off `pgrep -af x` outside a loop, `for` and `select`
loops, `kill -0 "$pid"` loops, exit-code-file polls such as
`until [ -f <rc> ]`, the words inside a quoted multi-word argument or a comment,
and `done < <(pgrep ...)` on a loop that is not itself a wait on `pgrep`.

Gate job exemption (#4267): a call that is nothing but one `gate_job.py run`
simple command (the basename, or the unexpanded `$GATE_JOB` / `${GATE_JOB}`
token, with or without `python3`) is a sanctioned poll and is exempt from the
repeat rule only. The bare no-op and bare `sleep` rules also apply to the job's
`--command` string, and the process-scan rule sees inside it, so a job cannot
carry a `sleep` poll or a `pgrep` loop past the guard. The same recogniser lets
`cw guard-git-stash` and `cw guard-hook-install` check the `--command` string.
See [Gate jobs](#gate-jobs-4267).

Confirm-job exemption: a call that is nothing but one
`cw review converge confirm-job ...` simple command (with or without its
`>`/`2>` redirects into `.cw/`) is the sanctioned poll of the detached
confirmation round, and is exempt from the repeat rule only. A compound call
(`; echo x`, `a && ...`), a `bash -c` wrapper, any other `cw review converge`
subcommand, or a command the tokeniser cannot parse is not exempt.

The matcher is best-effort, not adversarial. It tokenises with `shlex`
(comment-safe, so a trailing `# note` does not hide the next line) and follows
`bash -c` and `eval` scripts two levels deep.

- Missed (allowed): a loop inside a quoted command substitution, `out="$(while
  pgrep a; do ...; done)"`; `while ps ... | grep` loops; a function that wraps
  `pgrep` and is called from the loop; `for`-bounded polls; script files;
  scripts nested deeper than two levels. Heredocs have nine known residual
  gaps. A heredoc opened inside a double-quoted command substitution (`"$(cat
  <<EOF ... )"`, or the same in backticks) is not recognised, so the `"`
  characters in its body are read
  as shell quotes: an odd number of them mispairs the quoting that follows, so
  the command is either unparseable, or, when a later `"` (for example from a
  second such block) closes the pair, parses with the commands in between read
  as quoted text. In both cases a loop after the block can be allowed. A `<<`
  that is not a heredoc (`$[1<<2 ]`, `${x%<<}`, an array subscript) can be
  read as one; if a later quote then re-pairs the quoting, the commands in
  between are not checked. In a heredoc with an unquoted delimiter, two stray
  quotes in one body can pair around a `$(...)` (`don't $(while pgrep x; do
  sleep 1; done) can't`); the body then tokenises, so the substitution bash
  runs is not checked. A heredoc closed by `EOF)` inside an unquoted `$(...)`, or by
  `` EOF` `` inside backticks, has no terminator the
  guard sees, so the rest of the command is read as its body: two stray quotes
  there (one in each of two such blocks) can pair around a loop. A `((` that bash reads as two nested subshells
  (`((true); cat <<EOF ... )`) is counted as arithmetic, so a heredoc inside
  it is not recognised and a stray quote in its body can leave a loop after it
  unchecked. An unbalanced `((` inside a parameter expansion (`${x#((}`) is
  counted as arithmetic too and never closes, so no later heredoc is
  recognised and a stray quote in a later body can leave a loop after it
  unchecked. A `$'...'` delimiter that contains backslash escapes
  (`$'E\x4fF'`) is not decoded, so its terminator is not seen and the rest of
  the command is read as the body, with the same effect as `EOF)`. An unquoted
  delimiter that contains `$(...)` (`<<$(x)`) is cut at the `(`, so its
  terminator is not seen and the rest of the command is read as the body: two
  such heredocs with stray quotes can hide a loop between them. Heredocs
  opened in different shell scopes share one queue: in `cat <<OUT $(cat <<IN`,
  bash reads the `IN` body first, but the scanner reads the bodies in the order
  their openers appear, so a stray quote in each can pair around a loop between
  them. The scanner
  is not a shell parser, so this list of known gaps is not exhaustive: another
  form that misleads heredoc detection can leave the commands after it
  unchecked. A `bash -c` or `eval` script with an unterminated quote is
  skipped whole, including any line bash would run before the error, and so
  are any later `bash -c` or `eval` scripts in the same simple command; the
  commands around it are still checked.
- Heredoc bodies are read on their own, so a stray quote in one (`don't`) does
  not hide the commands after it. A body that does not tokenise is read again
  with its quote and backslash characters blanked and its `#` comments kept as
  text. Continued lines are joined first, except a line holding any `#`, so a
  command continued from such a line is read as two. A comment there ends the
  command before it and its words are still scanned, so a `pgrep` named in a
  comment inside a loop is refused, as is a loop that follows a `;` inside a
  comment; a `while` or `until` straight after the `#` opens no loop. A quoted
  word starting with `#` reads as a comment there too.
- Refused although harmless: a heredoc body that contains the loop; a heredoc
  body line starting with `while` or `until` (for example embedded Python),
  which opens a loop frame no `done` closes, so a later one-off `pgrep` in the
  same command is refused; a loop that only passes the word as an argument
  (`while read f; do grep pgrep "$f"; done`). A heredoc body line starting with
  `done` can also close a real frame early. Write such files with the Write
  tool instead.

The process-scan rule shares the `busy_wait_guard_enabled` switch (global and
per lane), so a lane that disabled the guard is not protected by the hook. The
prompt rule still applies there, and the codex and opencode runners, which have
no hooks, get the same rule as prompt text only. The hook takes effect once the
installed `cw` is upgraded.

Every block also records a `guard.busy_wait_blocked` event (see
[docs/events.md](../docs/events.md)) carrying the reason and a hash of the
command, so a false positive is visible to the operator rather than buried in
one worker's transcript. **The stored state is a truncated SHA-256 hash of the
whitespace-normalized command, never the command text** — shell commands
routinely carry secrets inline, and repeat detection needs only equality.

Global defaults live in `orchestrator.yaml`; each is overridable per lane, in
both directions (a lane can turn the guard off against an enabled global, or
on against a disabled one — the same shape `reap_policy` uses):

```yaml
# ~/.claude-workspace/orchestrator.yaml
busy_wait_guard_enabled: true          # default
busy_wait_guard_repeat_threshold: 3    # default
busy_wait_guard_window_seconds: 300    # default
```

```yaml
# ~/.config/cw/clients.yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    lanes:
      # A lane whose workers legitimately poll an external system.
      - name: integration
        busy_wait_guard_enabled: false
      # A lane that should trip sooner, on a tighter window.
      - name: fast
        busy_wait_guard_repeat_threshold: 2
        busy_wait_guard_window_seconds: 120
```

`null` (or an omitted key) on any of the three lane fields means "no override
— inherit the global", the same meaning `null` carries for `reap_policy`.

Config is re-read on every hook invocation (each is its own subprocess), so an
edit takes effect on the worker's next Bash call with no restart. The lane is
resolved from the `lane` key in the worker's `.claude/cw-context.json`
(schema v6); a context written before v6, or a session with no
lane, resolves the global defaults.

The guard fails open on every unexpected condition — unreadable stdin, a
missing or malformed context, a contended lock, a config that will not load.
A guard that crashed or blocked spuriously would wedge every Bash call in
every worker, which is strictly worse than not guarding.

#### Subagent Spawn Guard (#2211)

`cw agent-spawn-pre` — the PreToolUse hook on the `^(Agent|Task)$` matcher,
already present in every dispatched worktree for the unresolved-spawn stamp —
also applies a spawn-shape policy. In a **headless** worker it refuses a
spawn whose `subagent_type` is explicitly `fork` (any case) or blank, and
equally one that names no `subagent_type` at all.

A forked subagent inherits the parent's tools *and* its context, and takes no
`cw` roster entry, so cw can neither observe it nor stop it (#2017). #2211 is
the incident: a fork spawned for a read-only lookup inherited the
implementation mandate and pushed to a live feature branch. An untyped spawn
is unrostered for the same reason, and additionally leaves no record of what
it was permitted to do.

**Named spawns (#2688).** The same policy also refuses, in a headless worker,
a spawn whose top-level `name` is a non-blank string, whatever its type
(checked after the type, so a named fork is refused as a fork). `name` makes
the spawn an addressable in-process teammate: it goes idle instead of
returning, stays registered in the Stop hook's `background_tasks`, and so the
worker's session is never completed (daemon never stopped, next stage blocked
on `worktree_occupied`). The refusal tells the caller to retry the same call
without `name`; a plain subagent spawn reports back through the ordinary
completion notification. A blank or `null` `name` allows, and a non-string
`name` warns and allows. The Stop-hook reap rule for a teammate that gets past
this (a guard-off lane) is deferred to #2710, which also owns widening the
`agent_spawn_stamp.entries` capture once a teammate entry is observed.

**The toggle is a coarse kill switch.** `subagent_spawn_guard_enabled` gates
the whole spawn-shape policy: setting it `false` disables the #2211 fork and
omitted-type refusals as well as the #2688 named-spawn refusal, not only the
one you meant to turn off.

Interactive sessions are never affected, and any cwd with no ancestor
`.claude/cw-context.json` is structurally exempt.

```yaml
# ~/.claude-workspace/orchestrator.yaml
subagent_spawn_guard_enabled: true     # default
```

```yaml
# ~/.config/cw/clients.yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    lanes:
      # A lane whose workers legitimately fork.
      - name: experiment
        subagent_spawn_guard_enabled: false
```

The override is bidirectional and `null` (or an omitted key) means "inherit
the global", exactly as for the busy-wait guard above. Config is re-read on
every hook invocation, so an edit takes effect on the next spawn with no
worker restart.

The guard fails open on every unexpected condition. Refusing the omitted-type
case was gated on every `.claude/commands/*.md` spawn site naming a type
first — a refusal a caller has no correct retry for is an outage, not a
guard — which is now the case. If a spawn site is ever missed, the symptom is
an exit-2 refusal naming the shape, and the kill switch above is the
immediate remedy. See `.claude/commands/auto-dev-impl-appendix.md`, section
"Read-only helper spawns: capability, not instruction (#2211)".

#### Background Tool Guard (#2303)

`cw background-tool-guard-pre` — a PreToolUse hook wired as the third command
on the `"Bash"` matcher (after `cw guard-cwd` and `cw guard-busy-wait`) and as
the sole command on a `"Monitor"` matcher. In a **headless** worker it refuses:

- a Bash call made with `run_in_background: true`;
- any call to the Monitor tool.

Why it exists: a headless DAEMON session has exactly one completion-
notification path back into its own turn — the Stop hook's `background_tasks`
list, which tracks the Agent tool's subagent spawns (ADR-0003). A backgrounded
raw Bash call, or a task handed to Monitor, has no such path, so a turn that
ends waiting on one never resumes and the worker wedges. Three Stage-2 impl
subagents hit exactly that (#2250, #2280, #2275) after #2251 fixed the one
`/prep-pr` instance in prose. The same hooks fire for a subagent's own tool
calls in the worktree, which is the path those wedges took.

Interactive sessions are never affected — the Monitor/background guidance for
interactive orchestrators still applies there — and any cwd with no ancestor
`.claude/cw-context.json` is structurally exempt.

The refusal text names the sanctioned retry, in the foreground. Every quality
gate and every `git push` runs as a gate job, which has no time limit:
`python3 <path>/gate_job.py run --name <gate>` with the Bash tool call's own
`timeout` at least 200000 ms, then the printed command again while it says
`CW_GATE_JOB_PENDING` (`auto-dev.md` Worker Execution Discipline rule 8; see
[Gate jobs](#gate-jobs-4267)). A short network call keeps a shell-level
`timeout <N> <cmd>` with the Bash tool call's own `timeout` at least
`N * 1000` ms (rule 1). Any other long command also runs as a gate job,
`python3 <path>/gate_job.py run --name <label> --command '<cmd>'`, polled the
same way; it never ends a turn waiting on an untracked notification and is not
refused.

Every refusal records a `guard.background_tool_refused` event (see
[docs/events.md](../docs/events.md)) carrying the tool name, client, lane,
ticket, and — when the PreToolUse payload carries one — the calling agent's
`agent_id`.

```yaml
# ~/.claude-workspace/orchestrator.yaml
background_tool_guard_enabled: true    # default
```

```yaml
# ~/.config/cw/clients.yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    lanes:
      # A lane whose workers legitimately need a backgrounded call.
      - name: experiment
        background_tool_guard_enabled: false
```

The override is bidirectional and `null` (or an omitted key) means "inherit
the global", exactly as for the guards above. Config is re-read on every hook
invocation, so an edit takes effect on the next tool call with no worker
restart.

The guard fails open on every unexpected condition — unreadable stdin, a
missing or malformed context, an unexpected payload shape (which also prints a
`WARN (cw background-tool-guard-pre, #2303)` line), or a config that will not
load.

#### Shared-Hook Install Guard (#3076)

`cw guard-hook-install` — a PreToolUse hook wired as the fourth command on the
`"Bash"` matcher (after `cw guard-cwd`, `cw guard-busy-wait` and
`cw background-tool-guard-pre`). Its help line:

Refuse pre-commit install or uninstall from a headless worker's Bash call.

In a **headless** worker it refuses `pre-commit install` and
`pre-commit uninstall` in the common spellings: bare, behind `uv run`, `uvx`, `python -m pre_commit`, a venv path, an env assignment,
`cd ... &&`, a global option such as `-c cfg.yaml`, on any line of a
multi-line command, or inside `bash -c` / `eval` (followed two levels deep).
Both rewrite the `.git/hooks` directory every worktree of the repository
shares, and the hook they write pins `INSTALL_PYTHON` to the worker's own venv,
which is deleted when the worktree is cleaned up. Other subcommands
(`pre-commit run`, `install-hooks`, `init-templatedir`, `autoupdate`) and the
words inside a quoted argument (a commit message, an `echo`) are allowed. The
refusal text ends with:

Operator action: run `uv run pre-commit install --hook-type pre-commit` from the main checkout (`cw doctor` reports a missing or stale hook as `commit-hook/<client>` and a hook pinned to a worker venv as `hook-install-python/<client>`).

Interactive and operator sessions are never refused, and any cwd with no
ancestor `.claude/cw-context.json` is exempt. There is no config toggle and no
event: the guard only refuses something a worker must not do.

The guard is best-effort and fails open: unreadable stdin, an unexpected
payload shape, an unparseable command (an unterminated quote) and a fault
reading the worker's context file are all allowed. The handler catches only
`OSError`, `ValueError` and `TypeError`. Scripts that call `pre-commit`
internally and direct writes into `.git/hooks` are not caught, and command
substitution is not reliably caught.

A heredoc body is scanned like a command, each body on its own, so a stray
quote in one (`don't`) does not hide the commands after it. A body that does
not tokenise is read with its quotes blanked and its `#` comments kept as text.
Continued lines are joined first, except a line holding any `#`, so a command
continued from such a line is read as two.
A comment there ends the command before it and its words are still scanned, so
a command named in a comment is refused unless its first word touches the `#`.
A quoted word starting with `#` reads as a comment there too, so it can cut a
command short. There is no verdict
when the command still does not tokenise after being re-read without heredoc
detection. Nine known heredoc gaps remain. A heredoc opened inside a
double-quoted command substitution (`"$(cat
<<EOF ... )"`, or the same in backticks) is not recognised, so the `"`
characters in its body are read
as shell quotes: an odd number of them mispairs the quoting that follows, so
the command is either unparseable, or, when a later `"` closes the pair,
parses with the commands in between read as quoted text. In both cases a
refused command after the block can be allowed. A `<<` that is not a heredoc
(`$[1<<2 ]`, `${x%<<}`, an array subscript) can be read as one; if a later
quote then re-pairs the quoting, the commands in between are not checked. In a
heredoc with an unquoted delimiter, two stray quotes in one body can pair
around a `$(...)` (`don't $(pre-commit install) can't`); the body then
tokenises, so the substitution bash runs is not checked. A heredoc closed by
`EOF)` inside an unquoted `$(...)`, or by `` EOF` `` inside backticks, has no
terminator the guard sees, so the
rest of the command is read as its body: two stray quotes there (one in each
of two such blocks) can pair around a refused command. A `((` that bash reads as two nested subshells (`((true);
cat <<EOF ... )`) is counted as arithmetic, so a heredoc inside it is not
recognised and a stray quote in its body can leave a refused command after it
unchecked. An unbalanced `((` inside a parameter expansion (`${x#((}`) is
counted as arithmetic too and never closes, so no later heredoc is recognised
and a stray quote in a later body can leave a refused command after it
unchecked. A `$'...'` delimiter that contains backslash escapes (`$'E\x4fF'`)
is not decoded, so its terminator is not seen and the rest of the command is
read as the body, with the same effect as `EOF)`. An unquoted delimiter that
contains `$(...)` (`<<$(x)`) is cut at the `(`, so its terminator is not seen
and the rest of the command is read as the body: two such heredocs with stray
quotes can hide a refused command between them. Heredocs opened in different
shell scopes share one queue: in `cat <<OUT $(cat <<IN`, bash reads the `IN`
body first, but the scanner reads the bodies in the order their openers appear,
so a stray quote in each can pair around a refused command between them. The
scanner is not a shell
parser, so this list of known gaps is not exhaustive: another form that
misleads heredoc detection can leave the commands after it unchecked. A `bash
-c` or `eval` script with an unterminated quote is skipped whole, including
any line bash would run before the error, and so are any later `bash -c` or
`eval` scripts in the same simple command; the commands around it are still
checked.

**Coverage gap:** the guard lives in the Claude worker's
`settings.local.json`, which codex and opencode runners do not write, so a
worker on those backends is not guarded. `cw doctor`'s
`hook-install-python/<client>` check reports a hook such a worker installed.

#### Shared-Stash Guard (#1418)

`cw guard-git-stash` — a PreToolUse hook wired as the fifth command on the
`"Bash"` matcher (after `cw guard-cwd`, `cw guard-busy-wait`,
`cw background-tool-guard-pre` and `cw guard-hook-install`). Its help line:

Refuse bare git stash, stash pop and other shared-stack stash use from a headless worker's Bash call.

The git stash stack is one reflog shared by every worktree of the repository
and by every concurrent session. A `git stash pop` applies and drops the newest
entry, which may be another session's work, and a stash a worker never recovers
silently loses its own. In a **headless** worker the guard refuses the forms
that act on the default (newest) entry or push an untagged one:

- bare `git stash`, and `git stash -u`, `-k`, `-a` or `-- <paths>` with no message
- `git stash push` and `git stash store` with no non-empty message
- `git stash save` (deprecated), every `git stash pop`, and `git stash clear`
- `git stash apply` and `git stash drop` with no stash argument
- `git stash branch` with fewer than two positionals

These stay allowed because they name their target or tag their entry:
`git stash push -m <tag>` (also `-um`, `--message=`), `git stash apply <sha>`
(with `--index` or `-q`), `git stash drop <ref>`, `git stash store -m <tag> <sha>`,
`git stash branch <name> <ref>`, and the read-only `list`, `show` and `create`.
Detection sees through global options (`-C`, `-c`, `--git-dir`), `/usr/bin/git`,
`command git`, `env`, an env assignment, redirections, any line of a multi-line
command, and `bash -c` / `eval` (followed two levels deep). The words inside a
quoted argument (a commit message, an `echo`) are allowed. The refusal text
begins `BLOCKED (#1418): ` and ends with the safe form:

If you must stash, run `git stash push -u -m "<unique-tag>"`, capture the new entry's SHA with `git stash list --format='%H %gs'`, restore with `git stash apply <sha>` (never pop), then re-find the entry by tag and drop it.

Prefer a temporary WIP commit to a stash. The guard cannot verify that a tag is
unique or that a `drop <ref>` was re-found by tag; it only requires that the
stash names its target.

Interactive and operator sessions are never refused, and any cwd with no
ancestor `.claude/cw-context.json` is exempt. There is no config toggle and no
event. Worktrees pick the guard up on their next spawn (the settings file is
rewritten then); a session already running keeps the hooks it started with.

The guard is best-effort and fails open: unreadable stdin, an unexpected
payload shape, an unparseable command (an unterminated quote) and a fault
reading the worker's context file are all allowed. The handler catches only
`OSError`, `ValueError` and `TypeError`. Not caught: a git alias that expands to
`stash` (`-c alias.x=stash`), backtick substitution, and scripts that call git
internally. An unquoted `echo git stash pop` is a deliberate false positive; a
command that only mentions these words should put the text in a file
(`git commit -F <file>`).

A number before a redirection is judged as it is without the redirection:
`git stash drop 1 >/dev/null` is allowed like `git stash drop 1`, and
`git stash 2 >&1` is allowed like `git stash 2`. A number that touches its
operator (`2>&1`, `1>f`) is the redirection's file descriptor, not an argument.

A heredoc body is scanned like a command, each body on its own, so a stray
quote in one (`don't`) does not hide the commands after it. A body that does
not tokenise is read with its quotes blanked and its `#` comments kept as text.
Continued lines are joined first, except a line holding any `#`, so a command
continued from such a line is read as two.
A comment there ends the command before it and its words are still scanned, so
a command named in a comment is refused unless its first word touches the `#`.
A quoted word starting with `#` reads as a comment there too, so it can cut a
command short. There is no verdict
when the command still does not tokenise after being re-read without heredoc
detection. Nine known heredoc gaps remain. A heredoc opened inside a
double-quoted command substitution (`"$(cat
<<EOF ... )"`, or the same in backticks) is not recognised, so the `"`
characters in its body are read
as shell quotes: an odd number of them mispairs the quoting that follows, so
the command is either unparseable, or, when a later `"` closes the pair,
parses with the commands in between read as quoted text. In both cases a
refused command after the block can be allowed. A `<<` that is not a heredoc
(`$[1<<2 ]`, `${x%<<}`, an array subscript) can be read as one; if a later
quote then re-pairs the quoting, the commands in between are not checked. In a
heredoc with an unquoted delimiter, two stray quotes in one body can pair
around a `$(...)` (`don't $(git stash) can't`); the body then tokenises, so
the substitution bash runs is not checked. A heredoc closed by `EOF)` inside
an unquoted `$(...)`, or by `` EOF` `` inside backticks, has no terminator the
guard sees, so the rest of the
command is read as its body: two stray quotes there (one in each of two such
blocks) can pair around a refused command. A `((` that bash reads as two nested subshells (`((true); cat
<<EOF ... )`) is counted as arithmetic, so a heredoc inside it is not
recognised and a stray quote in its body can leave a refused command after it
unchecked. An unbalanced `((` inside a parameter expansion (`${x#((}`) is
counted as arithmetic too and never closes, so no later heredoc is recognised
and a stray quote in a later body can leave a refused command after it
unchecked. A `$'...'` delimiter that contains backslash escapes (`$'E\x4fF'`)
is not decoded, so its terminator is not seen and the rest of the command is
read as the body, with the same effect as `EOF)`. An unquoted delimiter that
contains `$(...)` (`<<$(x)`) is cut at the `(`, so its terminator is not seen
and the rest of the command is read as the body: two such heredocs with stray
quotes can hide a refused command between them. Heredocs opened in different
shell scopes share one queue: in `cat <<OUT $(cat <<IN`, bash reads the `IN`
body first, but the scanner reads the bodies in the order their openers appear,
so a stray quote in each can pair around a refused command between them. The
scanner is not a shell
parser, so this list of known gaps is not exhaustive: another form that
misleads heredoc detection can leave the commands after it unchecked. A `bash
-c` or `eval` script with an unterminated quote is skipped whole, including
any line bash would run before the error, and so are any later `bash -c` or
`eval` scripts in the same simple command; the commands around it are still
checked.

**Coverage gap:** the guard lives in the Claude worker's
`settings.local.json`, which codex and opencode runners do not write, so a
worker on those backends is covered by prompt text only (the shared stage
preamble and the codex fix-prompt scope rules), not by a hard check.

#### Host-Wide Kill Guard (#4062)

`cw guard-host-kill` is the sixth command on the `"Bash"` PreToolUse matcher
in a Claude-hosted headless worker's `settings.local.json`, after
`cw guard-git-stash`. It refuses `killall` in every form except its info
flags, and `pkill` except its info flags and the parent-scoped forms
(`-P <pid>`, `-P<digit or $>`, `--parent`, `--parent=...`) before any `--`.
The parent flag must be in option position: in `pkill -F -P1 x` the `-P1` is the
value of `-F`, so the call is refused.
A parent-scoped `pkill` that also carries `--inverse` (or an abbreviation such
as `--inv`), or a lowercase `v` in a short option (`-v`, `-fv`), is refused,
since that negates the parent scope too.
It finds the command word past keywords, `NAME=value` assignments and the
wrapper commands (`sudo`, `env`, `timeout`, `xargs` and the rest), and it
follows `bash -c`, `sh -c` and `eval` two levels deep. Operator and
interactive sessions are never refused. There is no toggle and no event.

**Unguarded session kinds:** the review fix agent and the address-review worker
run with `headless=False`, so `guard-host-kill`, `guard-git-stash` and
`guard-hook-install` do not refuse anything they run. For host-wide kills, the
rule in their prompt is their only protection. Extending the guard to those
sessions is tracked in #4155.

Refusal text (exit 2 on stderr) starts `BLOCKED (#4062): ` and ends with the
safe form, shown here on one line:

```text
To stop a process you started, signal its own pid: record it in this worktree when you start it (`mkdir -p "$(git rev-parse --show-toplevel)/.cw"; <command> & echo $! > "$(git rev-parse --show-toplevel)/.cw/<name>.pid"`), then run `kill "$(cat "$(git rev-parse --show-toplevel)/.cw/<name>.pid")"`; `pkill -P <pid>` signals that process's children. To bound a command, run it under `timeout <N>`.
```

Help line: `Refuse pkill and killall by name or pattern from a headless worker's Bash call.`

Residual gaps, allowed on purpose and documented here: `kill $(pgrep ...)`,
`pgrep ... | xargs kill` and a pid captured from `pgrep`, `pidof` or `ps`
(dataflow a token guard cannot follow); `fuser -k` (matches by file or port);
`kill -1`; `pkill -P 1` or `-P 0` (the parent value is not validated);
backticks and `$(...)` inside double quotes; `$VAR` as the command; `find
-exec`; `env -S`; `su -c`; `uv run pkill`, `flock`, `watch` and `parallel`
(runners the guard does not walk); `true;>log pkill x` and `true &&>log pkill x` (a separator glued to a
redirect is not a segment boundary); `pkill -P $(cat a.pid) --inverse` (the
unquoted substitution splits the command, so an inverse flag after it, `-v`
included, is not seen); `ssh host pkill` and `docker exec` (a remote process
table); a third level of nesting; and scripts that kill internally.
A command the shared scanner cannot parse at the top level is allowed too, as
for the sibling guards (#4149); a nested script it cannot parse is skipped and
the rest of the command is still checked. The list is not exhaustive: the guard
is best-effort and allows any shell shape or runner it does not model. Codex and
opencode workers are covered by prompt text only.

The guard reads `cw guard-host-kill` from each spawn's settings, so a worker
spawned after this change picks it up; a running worker keeps its own hook set.

## Orchestrator Configuration (`~/.claude-workspace/orchestrator.yaml`)

Controls the autonomous dispatch loop. Created with defaults on first run.

```yaml
tick_interval_seconds: 30

# Two-knob scheduler (RFC 0004 Phase 2). default_ceiling caps concurrent
# sessions per client (per_client_ceiling overrides per client);
# max_parallel_clients caps how many clients are eligible per tick
# (null = no limit). The legacy names default_max_parallel /
# per_client_max_parallel are deprecated aliases, still read on load.
default_ceiling: 1
per_client_ceiling: {}
max_parallel_clients: null
# ^ Runtime overrides for these knobs live outside this file, in
# ~/.local/share/cw/concurrency_overrides.json (ConcurrencyOverrides), and
# win over the declared values. `cw config concurrency set
# max_parallel_clients=N` writes the host-wide override; `cw config
# concurrency set ceiling=N -c <client>` (#2697) writes one client's
# ceiling override (taking precedence over per_client_ceiling for that
# client), and `cw config concurrency clear ceiling -c <client>` removes it.
# The -c forms refuse inside a dispatch worker and emit lane.config_changed
# (lane: null). `cw config concurrency get -c <client>` shows the effective
# value and its source.

# Host-capacity admission gate (#1444). Fleet-wide ceiling on concurrently-
# running DAEMON sessions across the WHOLE HOST, independent of (and folded
# into, via min()) the per-client available_client_slots math above. null
# (default) = feature off, byte-identical to pre-#1444 behavior. When set,
# excess PENDING work is never rejected/killed — a client whose turn this
# tick would exceed the remaining host budget is simply skipped with
# skip_reason=host_capacity_gated and retried on a later tick. The count
# excludes any DAEMON session whose owning TicketTask has been parked
# BLOCKED_ON_USER / AWAITING_OPERATOR_SIGNOFF by reconcile, so a stalled
# ("ghost") session under the default signal_only reap policy does not
# permanently strand a unit of host budget.
host_session_budget: null

linear_prefix_map: {}
# ^ routes a ticket-id prefix to the client/repo that owns it in a
# multi-client cw deployment — it is not provider selection. cw does not
# choose between tracker implementations in Python; the daemon's only
# programmatic tracker client is gh.py (GitHub-only), and all
# provider-portable ticket I/O is delegated to agent-native tools. See
# ADR-0013 (../docs/adr/0013-agent-delegated-ticket-work.md) for the full
# boundary.

operator_github_login_by_repo: {}
# ^ repo-keyed override for the GitHub login treated as "the operator" at
# client-less entry points (RFC 0011 follow-up, #1171) — see "Operator
# GitHub Login Override" below.

# REMOVED — process-kill timeouts (ADR-0014). The wall-clock budget and
# idle-watchdog machinery no longer exists: sessions are never dispositioned
# (TIMED_OUT, reverted, parked, daemon-stopped, worktree-removed) on elapsed
# time or transcript quietness. The following keys are ignored if present in
# an existing config (a one-time warning is logged at load): 
#   headless_timeout_by_tier, headless_timeout_by_stage,
#   idle_watchdog_by_tier, idle_watchdog_by_stage, idle_watchdog_seconds,
#   idle_retry_cap_by_tier, stalled_retry_cap_by_tier,
#   idle_confirm_observations, park_veto_cap,
#   salvage_skip_attention_threshold
# (`cw dev-queue add --timeout` was removed with them.)
# What replaces the signal those timers provided: the liveness-bucket ladder
# (`liveness_buckets_minutes` below) emits session.liveness_changed on
# transcript-staleness crossings, and a crossing into the top bucket by a
# roster-present session with no sentinel and no pending subagent emits a
# signal-only session.needs_attention (paused_status=session_unresponsive)
# plus a push notification — the orchestrator decides what happens next.

# Ceiling on a row's unproductive_attempts (claims that left RUNNING with no
# evidence of progress; #786, re-pointed at that counter by #1750) — a
# spawn-time admission gate (parks BLOCKED_ON_USER as attempt_cap_blocked
# instead of spawning again), not a process-kill timer. The raw `attempts`
# claim counter is never compared against it. Not charged (#2695):
# ambiguities_pending_resolution, premises_pending_verification and
# review_pending_approval parks, blocked results whose blocker.reason is
# operator-unavailable (push_auth_failed, operator_unavailable,
# dependency_unmerged, confirm_backend_unavailable,
# impl_comments_unreadable_after_regress), and raw-OSError or
# missing-`claude`-binary (ClaudeBinaryNotFoundError) spawn failures.
# plan_pending_approval still charges (auto_adopt_clean_plan
# can re-claim it without a human), as do plain CwError wraps from a
# non-zero `claude --bg` exit. Clear a park with `requeue --reset-attempts`.
global_attempt_ceiling: 10

# Consecutive spawn errors at which a lane's circuit breaker trips and
# pauses the lane. See #875. Worktree setup errors (WorktreeError) count on a
# separate counter that trips at 3x this value (derived, no knob), so a flaky
# worktree does not pause the lane as fast as a broken spawn backend (#2696).
# A tripped lane resumes via `cw lane resume`, or on its own once the
# auto-resume cool-down below elapses. `cw dev-queue status`, `cw lane ls` and
# `cw dev-queue show` print the trip's cause, recent errors and resume hint.
lane_circuit_breaker_threshold: 3

# Auto-resume for circuit-breaker lane pauses (#2696). After this many minutes
# the dispatch loop lifts the pause half-open: the next spawn is a probe, and
# one more failure of the kind that tripped it re-trips at once with a doubled
# cool-down (15, 30, 60, 120, then capped at the max below). That first probe
# spawn is not charged to the ticket's unproductive_attempts, so a lane-level
# fault never pushes a ticket toward attempt_cap_blocked. A spawn success
# resets the streak. The starved-lane page (lane_starved_notify_interval_minutes)
# is held for the first two trips of a streak and resumes at the third.
# Operator pauses (`cw lane pause`), pauses recorded before #2696 (shown as
# "legacy") and `paused: true` in clients.yaml are never auto-resumed; a
# clients.yaml pause still holds the lane after a circuit pause is lifted.
# Auto-resume is enabled by default; 0 disables it.
lane_circuit_auto_resume_minutes: 15
lane_circuit_auto_resume_max_minutes: 240

# Fallback window after a usage-limit cutoff, used when the reset time is
# absent or unparseable. When the spawn-time message names a reset time cw can
# resolve, dispatch backs off until that instant instead (clamped to 7 days);
# otherwise it waits this many seconds before retrying. The window is per
# client: only the client that hit the limit is held back, and each open
# window is recorded as a dispatch.usage_limit_armed event. See #1409.
# The same fallback sizes the host-wide codex usage-limit hold when a codex
# "hit your usage limit" message names no reset time; that hold covers every
# codex-backend row on the host, not one client. See #4171.
usage_limit_backoff_seconds: 3600

# Elapsed seconds before reconcile routes an emitted-but-unrouted sentinel
# (the Stop hook never fired). See #578.
sentinel_unrouted_check_seconds: 300

# Transcript-staleness ladder for Session.liveness_bucket (RFC 0008 W2):
# thresholds in minutes for [stale_15m, stale_30m, stale_45m], plus a
# per-stage override of the entry-point floor (default: impl 35 min, so
# normal impl-stage quiet spells don't emit spurious stale_15m noise).
liveness_buckets_minutes: [15, 30, 45]
liveness_first_bucket_by_stage:
  impl: 35

# Re-evaluation cadence (minutes) for the dead-session page
# (session.needs_attention) while a session stays latched at the top liveness
# bucket (stale_45m) with no bucket crossing (#1858). The page fires once per
# evidence key (#2153): a re-evaluation pages again only when the reason, the
# last content-bearing transcript timestamp, or the owned queue row's status
# changed. An unchanged death pages once, not once per interval. The name is
# kept for compatibility with existing orchestrator.yaml files.
liveness_attention_renotify_interval_minutes: 60

# Age bound (minutes) on the liveness sweep's subagent-await suppression
# (#2012). An outstanding `agent_spawn_stamp` in a worktree normally suppresses
# the distress signal above — the session is legitimately awaiting a subagent
# it dispatched. Before this knob that suppression had no expiry at all, so a
# session whose async dispatch silently never launched looked healthy forever.
# Past this many minutes the suppression lifts and session.needs_attention
# fires with paused_status `fix_loop_await_deadline_exceeded`. Signal-only: the
# deadline stops suppressing a signal, it never dispositions anything
# (ADR-0014). Only consulted for sessions already at the top staleness bucket,
# so values above liveness_buckets_minutes[2] have no additional effect.
fix_loop_await_deadline_minutes: 30

# `cw agent-spawn-verify` poll window and cadence, in seconds (#2012). Run that
# command in the same turn as an async subagent spawn to prove a subagent
# transcript actually appeared; exit 1 is a verification failure the caller must
# act on rather than awaiting a notification that will never arrive. Raise the
# window if healthy dispatches on this host report that failure — cold model
# starts, a contended host, or a network-mounted worktree can all push
# first-transcript latency past the default. `--poll-seconds` /
# `--poll-interval-seconds` override these for a single invocation. The auto-dev
# review fix loop no longer calls this synchronously (#2017 records a
# PendingFixDispatch handoff instead; cw.reconcile.fix_dispatch dispatches the
# fix agent asynchronously on a later reconcile tick); it remains an operator
# diagnostic.
agent_spawn_verify_poll_seconds: 20
agent_spawn_verify_poll_interval_seconds: 2

# session.needs_attention escalation latch: consecutive per-client
# freshness-gate blocks (RFC 0007 W2) at which a needs_attention event fires
# exactly once.
freshness_block_attention_threshold: 5

# Fixed interval (minutes) for the dispatch loop's cross-client staleness
# watchdog (#1875). Serves two purposes deliberately, not two knobs:
#   1. the per-client re-notify debounce for
#      session.needs_attention(paused_status="dispatch_loop_stale") — a client
#      whose last dispatch.tick is stale while it still has pending work pages
#      immediately on first detection, then again every N minutes until it
#      recovers; and
#   2. the minimum interval between the watchdog's own scans. The scan reads
#      and parses the ENTIRE events inbox (read_events' since_ts filters the
#      returned list, not the read cost), so running it on every 30s tick
#      against an unrotated inbox is real hot-loop cost.
# Splitting these into two knobs would only let them be set inconsistently:
# scanning more often than the debounce cannot produce an extra page, and
# scanning less often silently caps the page rate below the configured
# debounce. Same fixed-interval shape as
# lane_starved_notify_interval_minutes and the
# liveness_attention_renotify_interval_minutes re-evaluation cadence above —
# not exponential.
dispatch_stale_notify_interval_minutes: 15

# Maximum consecutive sentinel-stage-mismatch vetoes the phantom sweep grants a
# single already_refused session before letting the pending CRASH_COMPLETE
# proceed (#1449). Counts only vetoes that fire while the
# transcript is still LIVE on a session whose most recent tick refused a
# stage-mismatched sentinel, so 2 already reproduces the #1281 "would have
# crashed two sweeps after the refusal" window this bound fixes. On cap-fire an
# immediate session.needs_attention is emitted. Resets for free per pipeline
# episode (fresh Session object).
sentinel_mismatch_veto_cap: 2

# Review-recipe repeat-fire burst detector (RFC 0010 anomaly layer, #1201).
# When a single (ticket, recipe) records this many PR_ACTION_TAKEN events
# within review_recipe_repeat_fire_window_minutes, one
# session.needs_attention (paused_status="review_recipe_repeat_fire") fires on
# the exact crossing — surfacing a recipe thrashing on a PR that never clears
# its attention_state. The same pair also bounds dispatch (#2507): once the
# in-window count reaches the threshold, address_review and auto_fix_ci stop
# dispatching that (client, ticket, recipe) until the window slides, so the
# page fires once and nothing fires past it. This applies to every client:
# retries after a kill or a failed latch commit, auto_fix_ci live-session
# refusals and genuine re-armed episodes all count. A threshold <= 0 disables
# both the page and the bound. The sibling `cw doctor` liveness check needs no
# config.
review_recipe_repeat_fire_threshold: 5
review_recipe_repeat_fire_window_minutes: 20

# Reap policy: controls whether the reconciler destroys a stalled session
# or only signals for the orchestrator (ADR-0006 invariant 4; the orchestrator
# session is the authority that acts on the signal, ADR-0020).
#
# signal_only (default): when a session is detected as stalled/phantom,
#   the owning queue task is routed to BLOCKED_ON_USER. Session status,
#   worktree, and daemon surface are left intact for orchestrator review.
#   Re-detection on subsequent ticks is an idempotent no-op.
#
# auto: pre-#554 self-healing — stop the daemon surface, revert the queue
#   task to PENDING for retry. No reconcile act removes the worktree (ADR-0014).
#
# MIGRATION: existing deployments wanting self-healing must set:
#   reap_policy: auto
reap_policy: signal_only

# Daemon-side mechanical recovery reactor (RFC 0008 capstone, GitHub #1015).
# Opt-in, default false: the 3 recipes below requeue/restore TicketTasks in
# ways adjacent to reap_policy's own destructive-action gate above (ADR-0006
# invariant 4) -- nothing fires without an explicit opt-in in config, same
# fail-safe posture as reap_policy's signal_only default.
#
# When enabled, 3 recipes run every reconcile tick, each individually
# toggleable via concierge_recoveries (merged onto the all-true defaults --
# NOT a full-replace map; setting one key never silently disables the
# others):
#   false_park_requeue        -- requeue a stalled_retry_cap_parked (or
#                                 null-disposition) BLOCKED_ON_USER row once
#                                 its owning session is confirmed dead
#                                 (absent from the daemon roster, transcript
#                                 flat).
#   park_marker_poison_clear   -- close + requeue a row behind a session
#                                 whose park marker (silently_idle /
#                                 needs_salvage) has persisted for
#                                 consecutive_salvage_skips >= 1 and whose
#                                 transcript is confirmed dead.
#   cancelled_row_restore      -- restore a CANCELLED row to PENDING when its
#                                 worktree still has committed work ahead of
#                                 its base branch, so work is never silently
#                                 lost to a stray cancel.
#
# The first two recipes gate on unproductive_attempts < the resolved attempt
# ceiling (lane attempt_ceiling, else global_attempt_ceiling); at the
# ceiling the row is refused and left parked rather than requeued. See
# docs/dispatch-runbook.md's "Concierge & Watchdog" section (#11) for the
# full recipe preconditions and docs/events.md for the concierge.recovered
# event each recovery emits.
concierge_enabled: false
concierge_recoveries: {}
#   false_park_requeue: true
#   park_marker_poison_clear: true
#   cancelled_row_restore: true

# Gate-recipe automation master switch (RFC 0009, GitHub #1065/#1067). Default
# true: a ticket's size alone (`large_diff`, or a size-only Large park from a
# pre-v4 sentinel) never pages the operator, so a Large plan/review approval
# park is released
# automatically unless it touches a forbidden area, the operator set
# scope_hint: large, or the review's health is not PROCEED. A forbidden-area or
# degraded-health park is adjudicated by the orchestrator session; a
# scope_hint: large park is the operator's own opted-in human gate, so the
# orchestrator notifies the human instead. Set false to restore orchestrator
# approval of every Large gate (scope_hint: large still pages the human) -- a hard top-level
# short-circuit, the whole gate-recipes module becomes a no-op regardless of
# any per-lane or per-ticket enablement. When true, each recipe is still
# resolved per-lane / per-ticket via the 3-tier resolution below (both recipes
# default ON). See Gate Recipe Enablement below.
gate_recipes_enabled: true

# Review-recipe automation master switch (RFC 0010, GitHub #1096/#1097).
# Default false, mirroring concierge_enabled's fail-safe posture: when
# true, enabled review recipes react to PR review/CI/merge feedback with NO
# human in the loop (e.g. dispatching an /address-review session). Per-recipe
# enablement is still resolved per-lane / per-ticket -- see Review Recipe
# Enablement below.
review_recipes_enabled: false

# Red-shipped-PR signal master switch (GitHub #2945, RFC 0016 B2). Default
# true: each dispatch tick runs a read-only sweep (cw.shipped_pr_signal) over
# COMPLETED shipped rows whose hydrated CI is red; for an auto-merge-armed PR
# with a failing REQUIRED check it emits one session.needs_attention page
# (paused_status: shipped_pr_checks_failed) per episode and lists the row in
# `cw queue peek` as RED_SHIPPED_PR. The recovery is the explicit
# `cw dev-queue recover-red-pr`. Set false to stop the per-tick `gh` polls
# and the page; takes effect on the next tick. Global, not per-lane.
shipped_red_signal_enabled: true

# Review-debt close sweep master switch (GitHub #3044, RFC 0017 III2).
# Default true: at most once per 600s, the dispatch loop lists each
# github-issues client's OPEN `review-debt` issues and closes, as not planned
# and with one redacted comment, every issue whose linked PRs all closed
# without merging. Linear and other trackers are never touched, and
# `tracking.primary.auto_create_issues` does not gate it. Emits
# review.debt_closed / review.debt_close_failed. Set false to stop the
# sweep's `gh` calls and closes; takes effect on the next tick. Global, not
# per-lane. See docs/dispatch-runbook.md "Closing debt of PRs that close
# unmerged".
review_debt_close_enabled: true

# Stop-hook abandoned-exit park master switch (GitHub #2135). Default false,
# mirroring concierge_enabled's fail-safe posture: when true, `cw
# signal-stop` may move a dev-queue row RUNNING -> BLOCKED_ON_USER on the
# worker's recorded park marker alone, with NO human in the loop. This is a
# hard top-level short-circuit -- when false, a sentinel-less Stop defers
# exactly as it did before #2135 and the marker is not even read. Per-lane /
# per-ticket enablement is still resolved below -- see Abandoned-Exit Park
# Enablement.
park_on_abandoned_exit_enabled: false

# Codex review claim-match suppression master switch (GitHub #2210). Default
# false, mirroring concierge_enabled's fail-safe posture. Must be paired
# with `codex_review_tiers: {claim_suppression: true}` on the lane -- both, or
# nothing suppresses. Unlike the flags above it does NOT make the feature
# fully inert while off: for any ticket that has an adjudication ledger, the
# tier still records what it would have suppressed as a
# review.finding_claim_shadowed event. That is the measurement the default-off
# period exists for -- see Codex Claim-Match Suppression Gate below.
codex_claim_suppression_enabled: false

# SSH-agent-key preflight gate operator escape hatch (GitHub #1437). Default
# true (gate stays enforced) -- contrast concierge_enabled/
# review_recipes_enabled above, default-false because they gate NEW
# automation opting in. This field gates an already-live safety probe (#927):
# when the fleet-wide `ssh-add -l` probe reports no key loaded, every client
# stays PENDING (no claim, no attempts consumed) rather than risk a
# guaranteed-failing spawn. Setting this false bypasses that skip fleet-wide
# whenever the probe reports unavailable -- each bypass records a
# gate.ssh_key_bypassed event (forwarded to the operator channel by default)
# so the operator sees every suppressed gate.
ssh_key_gate_enabled: true

# Claim-time disk-pressure preflight gate operator escape hatch (GitHub
# #1887, split from #1858). Default true (gate stays enforced) -- same
# already-live-safety-probe posture as ssh_key_gate_enabled above. This
# field gates a `shutil.disk_usage` probe of the client's worktree-base
# mount: when free space drops below disk_pressure_min_free_gb, that
# client stays PENDING (no claim, no attempts consumed) rather than risk
# a session filling an already-tight disk. Setting this false bypasses
# that skip whenever the probe reports pressure -- each bypass records a
# gate.disk_pressure_bypassed event (forwarded to the operator channel by
# default) so the operator sees every suppressed gate. Since #2682 the gate
# also probes the mount holding the shared ~/.cw/tmp fallback dir when that
# differs from the client's worktree-base mount. Pressure there holds EVERY
# client PENDING (the fallback dir is shared), and setting this false
# bypasses it the same way, with the bypass event naming the mount.
disk_pressure_gate_enabled: true

# Minimum free space, in GB, required on a client's worktree-base mount
# before the disk-pressure gate above holds that client PENDING (GitHub
# #1887). Defined as DEFAULT_DISK_PRESSURE_MIN_FREE_GB in
# src/cw/models/orchestrator_config/constants.py -- a judgment default open to
# tuning per host/mount, not derived from a measured incident threshold.
disk_pressure_min_free_gb: 5.0

# Inode dimension of the same disk-pressure gate (GitHub #2470). A tmpfs can
# run out of inodes while bytes remain plentiful -- the 2026-09-27 ENOSPC
# incident -- and every dispatched worker's TMPDIR is <worktree>/.cw/tmp on
# this same worktree-base mount. The gate also holds a client PENDING when
# free inodes fall below the effective floor
#   max(disk_pressure_min_free_inodes,
#       disk_pressure_min_free_inode_fraction * total_inodes)
# The absolute floor protects small mounts; the fraction scales to large
# ones. Worked examples at the defaults: a 1M-inode tmpfs refuses below 50K
# free (both terms equal 50K); a 200K-inode mount still refuses below 50K
# (the floor dominates, 5% would be only 10K); a 50M-inode ext4 mount
# refuses below 2.5M free (the fraction dominates). A filesystem with
# dynamic inode allocation (btrfs reports 0 total inodes) never gates on
# this dimension. The first exhausted probe per episode also fires a
# per-client session.needs_attention with paused_status host_tmp_exhausted
# (edge-triggered; a healthy probe re-arms it) -- even when
# disk_pressure_gate_enabled is false, since that signal is informational.
# `cw doctor` reports the same thresholds as one worker-tmp/<client> check
# per client. Defined as DEFAULT_DISK_PRESSURE_MIN_FREE_INODES /
# DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION in
# src/cw/models/orchestrator_config/constants.py -- judgment defaults open to tuning
# per host/mount, not derived from a measured incident threshold.
disk_pressure_min_free_inodes: 50000
disk_pressure_min_free_inode_fraction: 0.05

# Pre-claim worktree-occupancy screen operator escape hatch (GitHub #2396,
# follow-up to #2077). Default true (gate stays enforced) -- use the
# per-client clients.yaml override for staged rollout; this global field is
# the explicitly audited fleet-wide emergency control. Same
# already-live-safety-probe posture as ssh_key_gate_enabled and
# disk_pressure_gate_enabled above. This field gates
# resolve_occupied_ticket_ids, the pre-claim screen that reads cw session
# state and the daemon roster (live_home_reason) to hold a PENDING ticket
# unclaimed (WORKTREE_OCCUPIED) whenever it cannot positively prove that
# ticket's worktree is free. Flip this to false if claims for a client
# stall with repeated WORKTREE_OCCUPIED skips on tickets whose worktrees
# are not actually in use -- setting it false skips the pre-claim
# precompute entirely and falls back to #2077's post-claim occupancy
# handling (WorktreeOccupiedError / HookContextConflictError), which still
# refuses a genuinely occupied worktree, just one claim later.
occupancy_gate_enabled: true

# Minimum elapsed seconds between PR-state hydration passes in the serve tick
# (GitHub #929). Gated off max(pr_state.hydrated_at) across dev-queue tasks —
# no separate timer state. Each pass fetches `gh pr view` for every open PR
# referenced by a dev-queue task, so lowering this increases gh API load.
pr_hydration_interval_seconds: 150

# Thresholds `cw doctor` checks events/inbox.jsonl against (GitHub #856).
# The inbox grows unbounded by default; when either threshold is exceeded,
# `cw doctor` reports the "inbox-size" check as failing and suggests
# `cw event prune`. Read-only: doctor never mutates or prunes the inbox
# itself. See docs/events.md's "Prune events" section for `cw event prune`.
inbox_size_warn_bytes: 5000000    # 5 MB
inbox_line_count_warn: 15000

# Size threshold `cw doctor` checks sessions.json against (GitHub #1999).
# Past it, `cw doctor` reports the "sessions-size" check as an advisory WARN
# (it does not fail doctor's exit code) and suggests `cw session prune`.
# Read-only: stat-only, doctor never mutates or prunes sessions.json itself
# (the dispatch loop's automatic prune below does, `cw doctor` only reports it).
# `cw session prune` keeps live and dev-queue-referenced sessions, so raise
# this if the warning persists after a prune.
sessions_size_warn_bytes: 15000000    # 15 MB

# Automatic bounded prune of terminal sessions (GitHub #2965, the pruning half
# of #2637). `cw dev-queue serve` archives old COMPLETED/TIMED_OUT sessions out
# of sessions.json after each tick, at most once per interval, using the same
# selection as `cw session prune` (archives land in sessions.<date>.json).
# It runs outside dispatch_tick, takes one bounded sessions_lock per run, and
# prunes at most `max_per_run` sessions (oldest first), so a large backlog
# drains over several runs instead of one long lock hold. Never pruned,
# regardless of age: ACTIVE/IDLE sessions, sessions with any dev-queue row for
# their (client, ticket_id), and the session_id of any row. `cw doctor`'s
# "sessions-auto-prune" check reports the last run (advisory; WARN only when
# the last run failed). Set enabled to false to keep only the manual command.
sessions_auto_prune_enabled: true
sessions_auto_prune_age_days: 30            # same as the manual retention
sessions_auto_prune_max_per_run: 500
sessions_auto_prune_interval_minutes: 60

# Retention for the shared ~/.cw/tmp fallback worker TMPDIR (#2682). Removes
# files and symlinks older than retention_days (by the newer of mtime/ctime)
# that no live process holds open or as cwd (Linux /proc; age-only elsewhere).
# Runs from the dispatch loop on its own interval. Not a reap_policy act.
# `cw doctor`'s "worker-tmp-fallback" check reports the mount, the last run and
# the /proc guard state (warns only when retention is enabled and the run failed).
worker_tmp_fallback_retention_enabled: true
worker_tmp_fallback_retention_days: 7
worker_tmp_fallback_retention_interval_minutes: 60

# Retention for the dated event-inbox archives (#4026). The inbox auto-prune
# moves pruned events into events/inbox.<UTC date>.jsonl; only
# `cw usage-report --flow` reads those files back (#4244), and it never changes
# them. Deleting them shortens the history that report can cover.
# `cw dev-queue serve` sweeps them hourly after a tick: a file whose
# filename date is more than this many days before today (UTC) is deleted.
# 0 keeps archives forever. Only inbox.<date>.jsonl names are touched: the live
# inbox.jsonl, cursors, lock files and the session-store archives
# (sessions.*.json in the state dir) are never deleted. `cw doctor`'s
# "event-archives" check reports the archive count, size, oldest date and the
# last sweep (advisory; WARN only when the last sweep failed).
event_archive_retention_days: 30

# Global default operator-signoff gate (RFC 0007 Phase 3, GitHub #990).
# "none" (default): no gate — the existing staged-advance rules apply.
# "operator": every ticket pauses at AWAITING_OPERATOR_SIGNOFF at the
#   REVIEW->FINALIZE checkpoint (the ship point) pending an explicit
#   `cw dev-queue approve`, unless overridden per-lane or per-ticket.
# Unlike reap_policy, an invalid value here raises loudly rather than
# silently falling back — a config typo must never silently disable the
# gate an operator is relying on. See Operator Signoff Gates below.
default_signoff: none

# Global default for the proactive finalize hold (RFC 0011 A3, GitHub
# #1160), used when neither the ticket (hold_finalize) nor its lane or
# client (finalize_gate) sets an override. "auto" (default): no hold. "manual":
# every ticket stops at the REVIEW->FINALIZE checkpoint with disposition
# `finalize_gate_held`, released by an explicit `cw dev-queue approve`.
# Invalid values raise loudly (same fail-closed rationale as
# default_signoff above).
default_finalize_gate: auto

# Retention window (hours) for per-session executor-diagnostics bundles;
# dispatch_tick's cleanup pass removes older bundles (GitHub #1239 — see
# docs/diagnostics-retention.md).
diagnostics_retention_hours: 24

# Operator-attention forward-set for the cw-operator SSE channel (RFC 0008
# W3, GitHub #1002) -- a declarative filter over the orchestrator event bus.
# Shown here with its defaults; omit this block entirely to use them.
# Like default_signoff (not reap_policy), an invalid value here -- an
# unknown event type, QueueItemStatus, or LivenessBucket -- raises loudly
# and crashes `cw queue-channel serve` at startup rather than silently
# under-forwarding. See docs/operator-channel.md for the full reference.
operator_channel_forward:
  event_types:
    - task.transition
    - task.deleted
    - session.needs_attention
    - pr.registered
    - pr.ci_failed
    - pr.review_received
    - pr.mergeable
    - pr.merged
    - session.liveness_changed
    - operator.escalation
    - ticket.approval_failed    # #2337 — correction for an approval whose queue mutation did not remain durable
    - gate.auto_approve_failed
    - gate.auto_approve_held    # RFC 0011 A3 — a finalize hold declined an auto-approval
    - pr.action_taken           # RFC 0010 — a review recipe acted on a PR
    - pr.action_failed
    - gate.ssh_key_bypassed     # GitHub #1437 — operator bypassed the ssh-key gate probe
    - gate.disk_pressure_bypassed  # GitHub #1887 — operator bypassed the disk-pressure gate probe
    - requeue.review_delivery_degraded  # GitHub #1730 — a review requeue ran without the operator's send-back
    - review.verdict_comment_skipped  # GitHub #3055, RFC 0019 O3 — a codex comment was not enqueued to the outbox (durable copy only)
    - ticket.snapshot_author_conflict  # RFC 0019 T2 (#3712) — a snapshot comment id was reported with a contradicting author_id
    - outbox.entry_unverified   # GitHub #3706 — an outbox post may be public but is unconfirmed
    - outbox.entry_skipped      # GitHub #3706 — an outbox entry's body was unreadable; it is not retried
    - outbox.entry_pending      # GitHub #3706 — an outbox entry went back to pending (binding unreachable, or held)
    # #3976 — the rest of the types `cw orchestrate watch` pages on (WATCHED_TYPES);
    # a repeat is suppressed until it resolves, as in the watch
    - session.timed_out
    - session.reap_proposed
    - session.stage_timed_out_retried
    - session.phantom_reverted
  task_transition_statuses:
    - blocked_on_user
    - awaiting_operator_signoff
    - completed
    - failed
    - cancelled
  liveness_min_bucket: stale_30m

# Attention Digest Window (RFC 0011 A6, #1162) -- shown with its defaults;
# omit these fields entirely to use them. A held (awaiting_operator /
# finalize_gate_held) session.needs_attention park buffers on the
# cw-operator SSE channel instead of paging immediately; the buffer flushes
# to one digest push per batch once BOTH the local-timezone delivery window
# below is open AND attention_digest_idle_floor_seconds has elapsed since
# the most recently buffered arrival. See docs/operator-channel.md's
# "Digest coalescing" section for the full contract.
#
# attention_digest_window_tz is fail-loud (like default_signoff, not
# reap_policy): an unresolvable IANA zone raises ValidationError at config
# load rather than silently falling back to UTC -- a typo here would
# otherwise silently open the window at the wrong local hour.
attention_digest_window_tz: America/New_York
attention_digest_window_start_hour: 8   # local to attention_digest_window_tz
attention_digest_window_end_hour: 20    # local to attention_digest_window_tz
attention_digest_idle_floor_seconds: 60

# Tool-name patterns denied to EVERY DAEMON worker spawn, forwarded as a single
# `--disallowed-tools=<comma-joined>` token (GitHub #726/#733). cw itself always
# denies `EnterWorktree` for spawned non-orchestrator workers (#3957); this list
# adds no operator restriction by default. Global by design — one fleet-wide
# policy, no per-lane/per-client override. Patterns use claude's
# `--disallowed-tools` glob syntax; entries must be non-blank and comma-free
# (comma is the join delimiter). Replaces the former hard-coded, tracker-gated
# Linear-MCP block.
#
# MIGRATION: a github-issues client that depended on the old automatic
#   mcp__plugin_linear_linear__* block (added in #726 to avoid a headless
#   Linear-OAuth stall) must now opt in explicitly:
#   disallowed_mcp_tools: ["mcp__plugin_linear_linear__*"]
disallowed_mcp_tools: []
```

Override a single ticket's scope tier at enqueue time (the former
`--timeout` flag was removed with the process-kill timeouts — see ADR-0014):

```bash
cw dev-queue add GEN-456 --client my-project --scope large
```

## Stage Stops (#4420)

`impl_gate: manual` stops a ticket before implementation. `review_gate: manual`
stops it before review. Set either on a client, on a lane, or on both. The
dispatcher parks the ticket at the stage it just finished, `BLOCKED_ON_USER`
with disposition `stage_stop_held`, and pages. One
`cw dev-queue approve <ticket> -c <client>` releases that one stop for that one
ticket and changes no setting (ADR-0027).

```yaml
clients:
  my-project:
    workspace_path: /path/to/repo
    impl_gate: manual        # every lane stops before implementation
    lanes:
      - name: default
      - name: careful
        review_gate: manual  # this lane also stops before review
```

- **Values.** Only `manual`. Omit the key for no stop; nothing changes for a
  configuration that sets neither key.
- **Inheritance.** The lane's key, then the client's. A lane cannot turn off a
  stop its client sets: a lane that must run without it needs the key moved off
  the client and onto the other lanes. There is no global default and no
  per-ticket flag.
- **What it holds.** A stop is approval to start the next stage. It does not
  limit actions inside a stage: the implementation stage pushes the branch
  before a review stop applies. Set `impl_gate` to stop before that push.
- **The stop before finalize** is `finalize_gate` or `signoff`. `finalize_gate:
  manual` can also sit on the client (#4424). The ticket's `--hold-finalize`
  comes first, then the lane's key, the client's, and `default_finalize_gate`.
- **Automatic releases do not cross it.** With `impl_gate` set, an approved plan
  already on disk does not skip the plan stage, and the `auto_adopt_clean_plan`
  recipe leaves the ticket parked. The recipe does the same for `review_gate`
  on a pipeline where review follows plan.
- **Direct stage entry checks stops too (#4423).** An operator's
  `cw dev-queue requeue --stage`, `add --stage` or `add --adopt-pr` releases the
  stop before the stage it names, for that ticket only. It refuses if it would
  also cross an earlier unreleased stop. A new row has crossed none, so every
  stop before its named stage counts. Inside a dispatch worker these commands
  release nothing: any stop they would cross refuses them. `finalize_gate`,
  `signoff` and `scope_hint: large` follow the same rule.
- **A stop that cannot apply is refused.** If the lane's pipeline lacks the
  stage, or starts with it, dispatch parks the lane's tickets as
  `stage_stop_unenforceable` before starting a worker. Remove the key or change
  the pipeline stages, then `cw dev-queue requeue`.
- **The `/auto-dev` monolith.** `cw spawn` refuses a prompt file that starts
  with `/auto-dev` when any lane of the client has one of these two keys,
  because one session runs every stage. Only these two keys refuse it;
  `finalize_gate`, `signoff` and their global defaults do not. Interactive
  `/auto-dev` is outside cw's control and these stops do not apply to it.
- **Older cw versions** reject a `clients.yaml` that contains these keys, or
  `finalize_gate` on a client. Upgrade every cw that reads the file before adding
  them, and remove them before a downgrade.
- **By hand only.** `cw lane set` refuses all three keys (ADR-0020). Edit the file,
  or run `cw guided apply` after a complete `/guided-issue` run (#4424). It saves a
  previewed change to these keys and nothing else, and `cw guided undo` restores
  them. A person runs both. They are refused in a dispatch worker and while the
  client has work in flight.

`cw config stops [-c CLIENT] [--json]` shows the effective stops for each lane,
where each value came from, and any that cannot apply. The JSON shape:

```json
{
  "schema_version": 1,
  "clients": [
    {
      "client": "my-project",
      "stops": {
        "impl": {"value": "manual", "source": "client"},
        "review": {"value": null, "source": "default"},
        "finalize": {
          "finalize_gate": {"value": null, "source": "default"},
          "signoff": {"value": null, "source": "default"}
        }
      },
      "lanes": [
        {"lane": "default", "declared": true, "stops": {}, "warnings": []}
      ]
    }
  ],
  "notes": ["..."]
}
```

A lane's `stops` has the same shape as the client's (shortened to `{}` above).
The client-level `stops` are those of a lane that sets nothing. `source` is
`lane`, `client`, `global` or `default`; `impl` and `review` never report
`global`; `signoff` never reports `client`, while `finalize_gate` can. `declared`
is `false` for the implicit `default` lane of a client with no `lanes`. Each warning has a
`code` (`stop_unenforceable_absent`, `stop_unenforceable_first` or
`finalize_stop_without_review`) and a `message`.

## Operator Signoff Gates (RFC 0007 Phase 3)

Lets the human require an explicit signoff before a ticket ships, gating the
REVIEW→FINALIZE transition (the point at which a ticket would otherwise
auto-advance or complete unattended). This is a gate the human explicitly opts
into, so per ADR-0020 clearing it stays theirs rather than the orchestrator
session's. Resolved with 3-tier precedence,
highest first:

1. **Per-ticket** — `cw dev-queue add GEN-123 --client my-project --signoff operator`
2. **Per-lane** — `signoff: operator` on a `LaneConfig` entry (see the `lanes`
   field above)
3. **Global default** — `default_signoff: operator` in `orchestrator.yaml`
   (see above)

When a ticket is gated, it parks at `AWAITING_OPERATOR_SIGNOFF` instead of
advancing (`cw dev-queue wait` exits `4`, its exit for every human-kept gate; `cw dev-queue status`'s lane
breakdown shows a `signoff=N` count alongside `blocked=N`). Clear the gate
with the same command used for an ordinary approval gate:

```bash
cw dev-queue approve GEN-123 --client my-project
```

A large-tier ticket with signoff configured requires **two** approvals at the
REVIEW stage: the first (ordinary `review_pending_approval`) approval re-routes
it to `AWAITING_OPERATOR_SIGNOFF` instead of advancing straight to FINALIZE; a
second `approve` clears the gate. To reject a signoff-parked ticket instead of
clearing it forward, regress it back to an earlier stage:

```bash
cw dev-queue requeue GEN-123 --client my-project --stage impl --regress
```

## Gate Recipe Enablement (RFC 0009 Phase 4)

Gate recipes (`cw.reconcile.gate_recipes`) clear a Large-tier approval gate
with **no review** unless a predicate names a reason it must stop: a forbidden
area or degraded review health (the orchestrator session adjudicates), or the
operator's own `scope_hint: large` (a human gate; see below).
A ticket's size alone (`large_diff`, over 10 files or 500 lines; since v4 size never sets the tier) is not one:
the ticket the operator wrote is what authorizes the work.

- `auto_approve_clean_review` releases `review_pending_approval` when the
  review's health recommendation is `PROCEED`, no forbidden area was touched,
  and at least one reviewer ran. MUST_FIX findings the fix loop already
  resolved, and deferred findings, do not block it.
- `auto_adopt_clean_plan` releases `plan_pending_approval` when no forbidden
  area is touched, the draft carries a valid `plan_draft_fingerprint` the
  approval binds to, and the row does not already hold an approval for that
  exact draft (the loop guard). A reviewed plan advances to IMPL; an
  unreviewed one goes back to PLAN for Plan Quality Review (its ambiguity
  scan already ran in the round that parked).

Neither recipe releases a row whose operator `scope_hint` is `large` ("gate
this ticket"). That is an opted-in human gate, like `signoff: operator` and a
finalize force-hold: the orchestrator notifies the human and never approves it
itself (ADR-0020). Nor do they release a row that is not at the gate's own stage, and the review
recipe never releases a row with an armed finalize hold. Dispatch does not
page (`session.needs_attention`) for a Large park a recipe will release on the
next reconcile tick. Each release emits `gate.auto_approved` and queues an
audit comment on the ticket through the outbox.

Whether a recipe fires for a given ticket is resolved with 3-tier precedence,
highest first:

1. **Per-ticket** — a `gate_recipes` map on the `TicketTask` (e.g.
   `{auto_approve_clean_review: false}`). There is **no CLI flag** for this
   tier yet; it is a data-model surface only.
2. **Per-lane** — a `gate_recipes` map on a `LaneConfig` entry (see the `lanes`
   field above).
3. **Hardcoded default** — both recipes default **ON**. A recipe absent from
   the ticket map and the lane map is enabled.

Independently, the module-wide master switch `gate_recipes_enabled` (in
`orchestrator.yaml`, default `true`) is a hard top-level short-circuit: when
`false`, **no** recipe fires regardless of any per-lane or per-ticket setting,
and every Large gate pages the orchestrator for a `cw dev-queue approve`
(except a `scope_hint: large` gate, which pages the human).

```yaml
# clients.yaml — keep orchestrator-adjudicated Large-gate approval on one lane only
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: supervised
        gate_recipes:
          auto_approve_clean_review: false
          auto_adopt_clean_plan: false
      - name: default   # both recipes on (hardcoded default)
```

Unrecognized recipe keys fail loud at config-load time (a typo like
`auto_aprove_clean_review` raises rather than silently no-opping).

## Large-Tier Release (#4209)

A `large`-tier ticket ships only when finalize's Step 4.0 finds a recorded review
approval valid for the head. `large_tier_release` names what else may clear that
check. Resolution, most specific first: the lane's `large_tier_release`, the
client's `large_tier_release`, then `approval`.

- `approval` (default) — only a recorded review approval valid for the head.
- `attestation` — a review sign-off attestation also clears it, when all of these
  hold: `cw review attestation check` is `valid` for the shipping head; the
  attestation's `engine` is set and equals the client's configured
  `review.engine.skill` (a `null` engine never counts); `verdict` is `PASS` and
  `counts.must_fix` is `0`; `overrides` is empty; `written_at` is at most 14 days
  old. Any failed condition falls back to `approval` and the park detail names
  it. A lane on `attestation` of a client with no review engine never releases.
- `off` — the tier never blocks finalize for the lane.

The same rule applies in `cw review check-approval` (Step 4.0), the dispatch claim
gate and the repair fence. `cw dev-queue show` prints a `large_tier_release:`
line naming the mode, the config tier that set it and the last rule used.
Contract: [headless-contract.md](../docs/headless-contract.md) section 13.6a.

```yaml
# clients.yaml — let a clean engine review clear the large tier on one lane
clients:
  my-project:
    workspace_path: /path/to/repo
    review:
      convergence: clean
      engine:
        skill: code-review
    lanes:
      - name: engine-reviewed
        large_tier_release: attestation
      - name: default   # approval, as before
```

## Review Recipe Enablement (RFC 0010 Phase 3)

Review recipes (`cw.reconcile.review_recipes`) are the review-feedback analogue
of the gate recipes above: each recipe reacts to a distinct PR **attention
state** (derived by `cw.pr_hydrate._compute_attention_state`) and takes a
matching action. The routing is 1:1 — a single PR is a candidate for one
recipe — with one documented exception: a `COMPLETED` row whose
`merge_blocked` PR is `CONFLICTING`/`DIRTY` is a candidate for both
`escalate_merge_block` (the page still fires) and `repair_changelog_conflict`.
Recognized recipe keys (RFC 0010 P4, #1099; #2771):

- `address_review` — PR review came back `changes_requested` (a formal GitHub
  review OR a plain issue/PR comment carrying cw's own blocking-review
  vocabulary, #1195); dispatch an `/address-review` session to mechanically
  work the requested changes.
- `auto_fix_ci` — PR CI is failing (`ci_failing`); re-enqueue the ticket so the
  dispatch loop's next tick re-enters auto-dev (coarse re-dispatch, not a scoped
  fix).
- `request_reviewer` — PR needs a reviewer (`no_reviewer`); request one per the
  repo's [Review Strategy Config](#review-strategy-config-rfc-0010-phase-4)
  (a `ci`-mode repo silent-skips — it relies on CI, requesting no reviewer).
- `escalate_merge_block` — PR is `merge_blocked`; emit one durable
  `PR_ACTION_TAKEN` escalation per merge-blocked episode (a one-shot latch on
  `TicketTask.escalate_merge_block_fired_at` clears when the PR leaves the state).
- `repair_changelog_conflict` (#2771) — a `COMPLETED` row's PR is
  `merge_blocked` + `CONFLICTING` + `DIRTY` and its only conflict is
  `CHANGELOG.md`; rebuild the file as main's text plus the branch's own
  `[Unreleased]` bullets, rebase the rest in a detached scratch tree, run the
  CHANGELOG freeze gate when `check_changelog_frozen.py` is present in the
  client repo, force-push with a lease, and re-arm auto-merge pinned to the new head only behind the
  review-approval and clean-mode tip fence (otherwise the PR is left unarmed
  with a `session.needs_attention` page). Any other conflict parks with a
  `disposition` on `pr.action_failed`; the row's status is never changed. It
  keeps an in-process attempt latch (3 attempts per PR, saturated on success
  and on every deterministic failure; a daemon restart permits one more), not a
  persisted `*_fired_at` field, so the doctor liveness check does not cover it.
  It spawns no LLM session, so usage limits do not apply. Operator view:
  [`docs/dispatch-runbook.md`](../docs/dispatch-runbook.md#changelog-only-conflict-repair-repair_changelog_conflict-2771).

They are a sibling of the gate recipes, **not** a reuse — a review recipe acts on
review/CI/merge feedback, a distinct action class from advancing an approval
gate, and operators configure the two independently. Whether a recipe fires for a
given ticket is resolved with 3-tier precedence, highest first:

1. **Per-ticket** — a `review_recipes` map on the `TicketTask` (e.g.
   `{address_review: true}`). There is **no CLI flag** for this tier yet; it is a
   data-model surface only.
2. **Per-lane** — a `review_recipes` map on a `LaneConfig` entry (see the `lanes`
   field above).
3. **Hardcoded default** — the recipe defaults **OFF**. A recipe absent from the
   ticket map and the lane map is disabled.

Independently, the module-wide master switch `review_recipes_enabled` (in
`orchestrator.yaml`, default `false`) is a hard top-level short-circuit: when
`false`, **no** review recipe fires regardless of any per-lane or per-ticket
setting. The per-lane resolution above only matters once the master switch is
`true`.

`address_review` and `auto_fix_ci` additionally act **only from the running
dispatch loop** (a dispatch tick). Operator commands that also reconcile
(`cw doctor --reap`) never fire them, and `cw status` and `cw list` do
not reconcile at all (#2938), so a read command cannot spawn an
`/address-review` worker or consume the recipe's one-shot latch. The latch is
committed only after the dispatch outcome (#2507), so a dispatch loop killed or
stopped between the decision and the spawn retries on its next start (within
the repeat-fire bound above). A `KeyboardInterrupt` or `SystemExit` during a
tick skips that tick's review dispatch rather than spawning a worker while the
loop shuts down.
`repair_changelog_conflict` likewise runs only from the dispatch loop (it
force-pushes). `request_reviewer` and `escalate_merge_block` run from every
reconcile.

```yaml
# clients.yaml — enable review recipes on one lane, leave the other off
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: fastlane
        review_recipes:
          address_review: true
          auto_fix_ci: true
      - name: default   # recipes stay off (hardcoded default)
```

Unrecognized recipe keys fail loud at config-load time (a typo like
`adress_review` raises rather than silently no-opping).

## Abandoned-Exit Park Enablement (GitHub #2135)

The Stop-hook **abandoned-exit park** moves a dev-queue row `RUNNING →
BLOCKED_ON_USER` when `cw signal-stop` fires with no sentinel and the worker
has recorded a `park_comment_marker` for the ticket — its own claim, written
with `cw signal-park` after its park comment posted, that it is taking that
exit (full contract: [`docs/session-disposition.md`](../docs/session-disposition.md)
§6c). It is a state-mutating auto-actor driven by the worker's recorded
marker, so it **ships dark** and is armed per-lane by the orchestrator session.

Whether it fires for a given ticket is resolved with 3-tier precedence,
highest first — the same shape as the gate and review recipes above:

1. **Per-ticket** — a `park_on_abandoned_exit` map on the `TicketTask` (e.g.
   `{park_on_abandoned_exit: true}`). There is **no CLI flag** for this tier;
   it is a data-model surface only.
2. **Per-lane** — a `park_on_abandoned_exit` map on a `LaneConfig` entry (see
   the `lanes` field above).
3. **Hardcoded default** — **OFF**. The key absent from the ticket map and the
   lane map means disabled.

Independently, the master switch `park_on_abandoned_exit_enabled` (in
`orchestrator.yaml`, default `false`) is a hard top-level short-circuit: when
`false` the park never fires regardless of any per-lane or per-ticket setting,
and the Stop hook does not even read the marker — behaviour is identical
to the pre-#2135 unconditional defer. The flag is only resolved after the
Stop hook has found a `RUNNING` dev-queue row for the session, and the resolved
config is memoized per `(client, lane)` for the life of that (short-lived)
process.

```yaml
# clients.yaml — arm the park on one lane, leave the other off
clients:
  my-project:
    workspace_path: /path/to/repo
    lanes:
      - name: fastlane
        park_on_abandoned_exit:
          park_on_abandoned_exit: true
      - name: default   # stays off (hardcoded default)
```

Unrecognized keys fail loud at config-load time (a typo like
`park_on_abandonned_exit` raises rather than silently no-opping). Resolution is
fail-closed end to end: a `clients.yaml` or `orchestrator.yaml` that cannot be
read or validated, an unreadable `dev_queue.json`, a ticket whose client is
absent from `clients.yaml`, a row riding a lane that client never declares,
and an absent lane entry all leave the park disabled, never enabled. The
declared-lane check runs **ahead** of all three tiers above, so a per-ticket
override cannot open a lane nobody armed. A failure is logged once per
`(client, lane)` per process at WARNING with the names and the error class,
and never raises out of the Stop hook.

## Review Strategy Config (RFC 0010 Phase 4)

The `request_reviewer` review recipe (above) needs to know **who** to request as
a PR reviewer. That policy lives in the repo's `.claude/project-config.yaml`
(repo-committed, sibling to the `tracking:` / `review:` / `pr:` keys) — **not**
in `clients.yaml`, because it is a per-repo property, and **not** in the existing
`review:` key (that is auto-dev's own self-review loop, a different concern).

```yaml
# .claude/project-config.yaml
review_strategy:
  mode: ci                       # ci | repo_owner | reviewer_team
  repo_owner: <gh-login>         # required when mode: repo_owner
  reviewer_team: <org>/<team>    # required when mode: reviewer_team
```

- `mode: ci` (the default when the key or file is absent) — rely on CI; the
  `request_reviewer` recipe silent-skips, requesting no reviewer.
- `mode: repo_owner` — request the `repo_owner` GitHub login.
- `mode: reviewer_team` — request the `reviewer_team` `org/team` slug.

Resolution is fail-safe (`cw.review_strategy.resolve_review_strategy`): a missing
file, malformed YAML, or an unrecognized `mode` degrades silently to `ci` so
reconcile never wedges on a typo. A `repo_owner` / `reviewer_team` mode whose
handle is missing is surfaced by `cw doctor` as a **warning** (not a hard fail),
and the recipe's act phase records a `PR_ACTION_FAILED` correction rather than
requesting a bogus reviewer. For `claude-workspace` itself the key is set to
`mode: ci`, so `request_reviewer` is a documented no-op here.

## Review Debt Filing (`tracking.primary.auto_create_issues`, #3041)

`cw review adjudicate` files deferred findings at deferral time (RFC 0017
(pending merge) D-7), as one `review-debt` roll-up issue per queue ticket: a
checklist with one item per finding, continued in a numbered issue past 60000
characters (`docs/dispatch-runbook.md` "Review debt filing"). Whether cw may publish those
tickets itself is a per-repo opt-in in `.claude/project-config.yaml`
(repo-committed), under the same `tracking.primary` block that
`cw.tracker.resolve_tracker` reads:

```yaml
# .claude/project-config.yaml
tracking:
  primary:
    system: github-issues          # github-issues | linear
    auto_create_issues: true       # bool; absent means false
```

- **Type and default:** a YAML bool. Absent, `null`, a string such as `"true"`
  and any other non-bool value all mean `false`: only a literal YAML `true`
  files.
- **`true` on a `github-issues` client:** cw lists each deferral in the queue
  ticket's roll-up issue through `gh` with the `review-debt` label (created once
  per run with `gh label create --force`), deduplicating against the dev-queue
  row's `review_debt` records and then the `<!-- cw-review-debt: <key> -->` body
  marker among open `review-debt` issues. The marker is found in a roll-up item
  and in a legacy per-finding issue alike, so a finding a legacy issue already
  tickets is not listed again; legacy issues are never edited.
- **`false` or absent on a `github-issues` client:** emit-only. cw writes
  redacted payloads to `.cw/review-debt/` and records `mode: emitted` rows;
  nothing is published. Step H3 or the operator files them.
- **`linear`:** the key is not consulted. cw always emits and the worker files
  through MCP (`cw review debt emit`, then `cw review debt record --ids <file>`).
  Any other or unset `system` skips filing with friction
  `debt_filing: skipped_no_tracker`.
- **When it files:** at deferral time for `cw review adjudicate`, and once at
  finalize Step 4d (`cw review debt file`) for the codex and opencode lanes. The
  codex loop and `record-round` only write defers to `.cw/deferred-findings.md`;
  `cw review debt file` skips an unticketed defer that none of the last two
  recorded review rounds raised (`last_seen_round` in the convergence ledger),
  and files everything when the ledger is absent or unreadable.
- **Where it is read:** from the client's `workspace_path`
  (`.claude/project-config.yaml` at its root), through
  `cw.project_config.load_project_config_dict`. A missing file or malformed YAML
  reads as `false`.
- **Public repos:** a PUBLIC repo does not refuse filing. Titles and bodies pass
  through `redact_post_text`, which is the only content gate, so with `true` a
  deferred finding's summary, rationale and evidence are published without a
  human reading them. Leave it `false` for a repo that must not auto-publish.
  Filing does refuse when `gh repo view` cannot determine the repo's visibility.

This repo sets `auto_create_issues: true`. See `docs/dispatch-runbook.md`
"Review debt filing" for dedup, budget and recovery.

## Review Debt Auto-Enqueue (`review.debt_autoenqueue`, #3045)

RFC 0017 D-8. When a PR merges, cw can queue that PR's review-debt tickets into a
dedicated debt lane, one row per ticket, so the debt is worked without a manual
`cw dev-queue add`. Off by default.

```yaml
clients:
  acme:
    lanes:
      - name: default
      - name: debt
    review:
      debt_autoenqueue:
        lane: debt
```

- **Presence is the toggle.** The block present means on; absence means off. There is no
  `enabled` flag. The block takes one field, `lane` (non-empty), and rejects other keys.
- **The lane must be declared.** `lane` must be one of the client's explicit `lanes:`
  entries. A client with no `lanes:` block fails config load, even for `default`, because
  the check reads the declared lanes, not the synthesized default. The error names
  `review.debt_autoenqueue.lane`, the client and the declared lanes.
- **Operator-only.** No worker or `cw lane set` path writes it. It is not stamped into
  `.claude/cw-context.json`.
- **Not retroactive.** The consumer starts at the end of the event inbox on its first run,
  so enabling the toggle never back-fills earlier merges. Enqueue older debt by hand with
  `cw dev-queue add`.
- **One level deep.** A debt ticket filed from a row that already sits in the debt lane is
  filed but never auto-queued. The parent's lane is read when the merge happens, not when
  the debt was filed.
- **Which records.** Any review-debt record with a ticket ID qualifies, on any tracker and in
  any mode. A record whose `pr_url` names a different PR is skipped (`pr_mismatch`); a record
  with no `pr_url` falls back to the merged PR. Dedupe is by debt ticket ID within one merge,
  so a roll-up issue (one ID, many records) is one queued row.
- **Linear caveat.** cw checks only the shape of a Linear ID, not that the ticket exists, and
  there is no ticket-state check at merge time. A debt ticket closed between filing and merge
  is still enqueued.
- **No sibling rows.** An existing row for the same `(client, ticket_id)`, at any status or
  stage, blocks the enqueue (`row_exists`). Idempotency comes from that check plus the
  cursor; see `docs/dispatch-runbook.md` "Review debt auto-enqueue".
- **Removing the lane.** `cw lane rm` refuses to remove the lane this key names, and the
  error names the key.

Example: `review: {debt_autoenqueue: {lane: debt}}`, with `debt` declared under `lanes:`.

## Reviewer Agent-Spec Global Fallback (`agent_spec_global_fallback`, #1773)

Repo-level opt-out for one specific reviewer input: whether a reviewer role
whose repo-tracked agent specification is missing or blank may fall back to
the operator's own `~/.claude/agents/<role>.md`. Every other reviewer input
(diff, plan/ticket context, project rubrics, sensitive-file hits) is always
inlined from the worktree only — the agent spec is the one documented
exception (see `src/cw/codex_review/_context.py`'s module docstring).

```toml
# pyproject.toml (repo root — this key is read from the worktree's own
# pyproject.toml, same file as `[tool.ruff]`)
[tool.cw.codex_review]
agent_spec_global_fallback = false
```

- **Table**: `[tool.cw.codex_review]` in the repo's `pyproject.toml`.
- **Key**: `agent_spec_global_fallback` — type `bool`.
- **Default**: **enabled** (`true`). A missing `pyproject.toml`, a missing
  `[tool.cw.codex_review]` table, a missing key, a non-boolean value, or
  malformed TOML all leave the fallback ON — only an explicit `false` turns
  it off (`_load_agent_spec_fallback_gate`, fail-safe by design: a repo that
  cannot be parsed must not silently change reviewer behavior).

**What enabling means (default):** for each reviewer role, the worktree's
`.claude/agents/<role>.md` wins whenever it exists and is non-blank. A
missing or blank repo copy falls through to
`~/.claude/agents/<role>.md` on the machine running the review.

**What disabling means:** the global fallback step is skipped entirely. A
repo with no local spec for a role has that role run with an empty
`## Agent Specification` section — reported as unspecified, never silently
filled in from whatever happens to be on the executing host.

**Why disable it:** a global fallback makes reviewer prompt content depend
on the executing host's `~/.claude/agents/` — the same diff, reviewed on two
different hosts, can be reviewed against two different specifications. A
repo that needs its reviewer prompts to be strictly reproducible
cross-host — notably one just adopting `cw` review and wanting every input
grounded in tracked files from day one — sets this to `false`.

**Provenance either way:** which source resolved for each role (`repo`,
`global`, or `none`) is recorded per-role on the review verdict
(`ReviewVerdict.agent_spec_status`) and always rendered into the posted
verdict comment — either `_Agent specs loaded for all N reviewer role(s)._`
or an `**AGENT SPEC(S) UNSPECIFIED**` / `**ALL AGENT SPECS UNSPECIFIED**`
line naming the affected role(s), regardless of whether the gate is on or
off.

This gate is documentation-only in scope here — it does not change the
default, the precedence order, or the resolution behavior (all settled by
#1773 and covered by `tests/test_codex_review_context.py`'s
`TestLoadAgentSpecFallbackGate`).

**`cw doctor` visibility (#1776):** the `agent-spec-drift/<client>` check
resolves every reviewer role for every configured client using this exact
gate and reports the per-client, per-role result (repo-local / global
fallback / absent) so a missing or blank spec surfaces at setup time instead
of on the next review pass.

## Operator GitHub Login Override (RFC 0011 follow-up, #1171)

`ClientConfig.operator_github_login` (see [Client Fields](#client-fields)
above) overrides the GitHub login treated as "the operator" — but it only
applies at call sites that have a `ClientConfig` in hand. Three call sites are
client-less by construction (a PR-scoped or webhook entry point with no
client context to resolve): `cw review register <pr>`, the `review_requested`
webhook, and `hydrate_pr_states`'s serve-tick PR poll. For these,
`orchestrator.yaml`'s `operator_github_login_by_repo` (a `dict[str, str]`
keyed by exact-string `"owner/repo"`, case-sensitive, default `{}`) fills the
same role, keyed by the PR's repo instead of by client.

Precedence (highest to lowest):

1. `ClientConfig.operator_github_login` — wins when a `ClientConfig` exists
   and sets it. Not consulted by the three client-less call sites above (no
   `ClientConfig` exists for them to read).
2. `orchestrator.yaml`'s `operator_github_login_by_repo[repo]` — consulted
   only by the three client-less call sites, via
   `cw.operator_identity.resolve_operator_login_for_repo`.
3. `cached_gh_login()` — the runtime-resolved, process-cached `gh api user`
   login. Final fallback when neither of the above applies.

```yaml
# orchestrator.yaml
operator_github_login_by_repo:
  acme/widgets: alice-alt-account
```

`resolve_operator_login_for_repo` is a pure dict lookup — it never calls
`cached_gh_login()` itself, so populating this map adds no extra `gh api
user` subprocess calls even though `hydrate_pr_states` may call it once per
candidate PR repo per tick (see the #1195 RISK note on
`cw.pr_hydrate.hydrate_pr_states`).

## Sprint Buildout Config

`cw sprint plan` (driven by `/sprint-buildout`) turns an RFC's `## Tickets`
section into GitHub milestone/epic/ticket drafts. It needs to know this repo's
title/label/footer conventions — the `sprint_buildout:` block in
`.claude/project-config.yaml` (repo-committed, sibling to `tracking:` /
`review_strategy:` / `pr:`) records them so buildout is transcription, not
archaeology; it does not rediscover these conventions by reading prior issues
each time.

```yaml
# .claude/project-config.yaml
sprint_buildout:
  milestone:
    title_pattern: "v{version} — {rfc_title}"
  epic:
    title_pattern: "epic: {name}"
    labels: []                          # epics are deliberately unlabeled
    children_marker: "<!-- children -->"
  ticket:
    title_pattern: "RFC {rfc_num} {code} — {name}"
    labels: [feature]
    footer_pattern: "Part of RFC {rfc_num} Wave {wave} (Sprint {sprint})"
    footer_epic_clause: ", Epic #{epic}"  # appended only when the ticket has an epic
  notion:                               # omit this block ⇒ the Notion phase skips
    data_source: "collection://673ac7cd-797a-4c76-b9eb-fb5bc7ee050a"
    project_page: "38b59b27-0a42-81da-b234-ea951daa0216"
    sprint_page_properties:
      Type: Sprint
      Status: Planning
      Repo: claude-workspace
```

Every key is required except `notion:` and the two `labels:` lists (`epic.labels`,
`ticket.labels`), which default to `[]` when omitted — an empty label set is a
valid convention, not a config error. Omitting the `notion:` block entirely is
how the skill knows to skip its Notion mirroring phase — there is no separate
boolean flag; presence of the block is the enablement signal, but a *present*
`notion:` value that isn't a mapping (e.g. a stray `notion: true`) is treated
as malformed, not as an opt-out. A missing `sprint_buildout:` block itself, a
missing/malformed `milestone:`, `epic:`, or `ticket:` section, a missing
required key within one of those sections (e.g. `epic:` without
`children_marker`), or a malformed `notion:` value is a hard refusal
(`RfcContractError`), not a silent default — buildout output would otherwise
depend on guessed conventions.

`ticket.footer_epic_clause` is appended to `ticket.footer_pattern` **only**
when a ticket declares an epic. An epic-less ticket's footer omits the clause
entirely — it is not a template substitution rendering an empty or em-dash
placeholder value. For example, with the config above, a ticket with no epic
gets `Part of RFC 0011 Wave 0 (Sprint 0)`; a ticket with `Epic: I` gets `Part
of RFC 0011 Wave 1 (Sprint 1), Epic #I`.

## Quality Gate Timeouts (`quality_gates.timeouts`, #2758)

**No longer bounds a Claude-native gate run (#4267).** Every quality gate, at
the impl, review, PR and finalize sites, now runs as a gate job with no time
limit (see [Gate jobs](#gate-jobs-4267) below), so no Claude-native gate reads
this key. The values are a signal threshold only (the codex `gate_slow` signal),
never a budget, and `prep_pr_state.py` has no poll limit and no `gate-elapsed`
subcommand.
`prep_pr_state.py gate-timeout` still answers, and the map is still parsed and
validated as described below; it only matters to a caller that asks for it,
such as the fallback path on a host without the job runner.

`prep_pr_state.py gate-timeout <gate-name>` reports each gate's foreground
ceiling. The built-in table (`mypy` and `pytest` 600 s,
`pre-commit` 480 s, anything else 480 s) can be raised or lowered per repo in
`.claude/project-config.yaml`:

```yaml
# .claude/project-config.yaml
quality_gates:
  timeouts:
    pre-commit: 600     # seconds; covers pre-commit-run and pre-commit-run-2
```

- **Matching.** Keys match gate names (as `detect-gates` prints them) by longest
  hyphen-delimited prefix, the same rule as the built-in table: `pre-commit`
  covers `pre-commit-run-2`, and an exact `pre-commit-run-2:` key beats it. A
  gate with no configured key keeps the built-in value.
- **Clamp.** No ceiling can exceed the Bash tool's 600 s foreground cap. A
  larger value resolves to 600; the `gate-timeout` JSON then reports
  `clamped: true`, the requested value in `configured_s`, and a `note`
  explaining the clamp. Every response also carries `source`
  (`project-config` or `default`).
  Inside a subagent the effective limit is 180s whatever this value (`auto-dev.md` Worker Execution Discipline, *Subagent ceiling*), so headless finalize runs the gates itself before spawning `/prep-pr` (#4064). A one-hour subagent prompt-cache TTL also lifts it; cw does not set it.
- **Invalid values.** Each value must be a positive integer of seconds
  (booleans, floats, strings, `0` and negatives are rejected). A bad entry is
  skipped with a warning on stderr and does not affect its siblings. A
  malformed or unreadable file, or a `quality_gates` / `timeouts` value that is
  not a mapping, falls back to the built-in table with a warning. A missing
  file is silent.
- **Without PyYAML.** The script also runs under a bare `python3`. There it
  reads only the canonical block shape shown above (a column-0
  `quality_gates:`, a nested `timeouts:`, one `key: value` per line; comments
  allowed). Flow style such as `quality_gates: {timeouts: ...}` is reported
  with a warning and ignored. The sibling `quality_gates.autofix:` and
  `quality_gates.accept_hook_rewrite:` maps are ignored by this scanner (it
  reads only `timeouts:`).
- **Path.** The file is read relative to the current directory, like
  `.claude/prep-pr-state.json`, so run `/prep-pr` from the worktree root.

This key is unrelated to the `quality_gates:` key removed by #1616 (that one was
never read). `claude-workspace` sets `pre-commit: 600`: its full hook suite runs
the test suite and outgrew the 480 s default.

### Gate jobs (#4267)

A Claude-native worker runs each quality gate and each `git push` on a PR or
finalize site (`/prep-pr` Steps 1, 7 and 8, ship-it Step 2, finalize Steps
4c.1b, 4c.2, 4c.5 and 4c.6) as a gate job, through
`.claude/scripts/gate_job.py` (installed by `scripts/install-skills.sh`; the
resolver probes `.claude/scripts/`, `scripts/`, then `~/.claude/scripts/`). No
config key sets it.

- **Start or attach, then poll.** `gate_job.py run --name <gate> [--command
  '<cmd>']` starts the gate as a detached job, or attaches to the running job
  for the same gate, HEAD and tree, and waits up to 160 s. A caller gives each
  call a Bash tool `timeout` of at least 200000 ms and no shell `timeout`
  wrapper. While the job runs the call exits 75 with a `CW_GATE_JOB_PENDING
  job=<id> elapsed_s=<n> pgid=<n>` line naming the poll command,
  `gate_job.py run --job <id>`, which the caller runs again. A call with no
  DONE line has no verdict.
- **Verdict.** `CW_GATE_JOB_DONE ... exit=<code>` is the only verdict; the
  gate's output is replayed between two DONE lines, and `<code>` is the gate's
  own status, 75 included. `CW_GATE_JOB_STALE` (HEAD or tree moved; same
  replay and `log=` path), `CW_GATE_JOB_LOST`, `CW_GATE_JOB_COLLECTED` and
  `CW_GATE_JOB_ERROR` are not verdicts. `CW_GATE_JOB_NOT_RUN` (three lost jobs
  for one gate) is the `gate_not_run` park (`docs/headless-contract.md`).
- **No time limit, no timer.** `elapsed_s` and `pgid` are information only:
  cw compares, signals and kills nothing. End a hung job by hand
  (`docs/dispatch-runbook.md`, "Hung or slow gate job"). Inside a job the
  runner waits for the [host gate slot](#host-gate-slot) itself instead of
  exiting 75 busy.
- **State.** Jobs live in `<worktree>/.cw/gate-jobs/<id>/` (gitignored):
  `job.json`, `process.json`, `output.log` and, once the gate exits,
  `exit.json`.
- **Turn end and emit.** While a job is live, the Stop hook blocks a headless
  turn from ending (early return `gate_job_running`) and `cw result emit`
  refuses, each naming the poll command.
- **Guards.** `cw guard-busy-wait` exempts a lone `gate_job.py run` call from
  its repeat rule only; see [Busy-Wait Guard](#busy-wait-guard-1946).
- **Fallback.** With no usable `gate_job.py`, or a start call that printed
  `CW_GATE_JOB_ERROR ... job=none`, the caller runs today's foreground path
  with a `gate_job_unavailable: <cause>` friction line. Re-run
  `scripts/install-skills.sh` to install the runner.

### Host gate slot

Concurrent all-core test runs (`pytest -n auto`, `-n logical`) oversubscribe the
host, and one of them then crosses the 600 s foreground ceiling. A host-wide
slot lets one such run use the host at a time. It is a `flock` on
`~/.cw/gate-slot.lock`, held by `.claude/scripts/gate_slot.py` for the length of
the run, shared by every client and repo of one user. No config key sets it: a
gate is slotted when `detect-gates` marks it `host_slot: true`, which it does for
a command that runs pytest with an all-core flag (on this repo,
`pytest-not-integration`). Serial gates are never slotted.

- **What is slotted.** `/prep-pr` Step 7, finalize Steps 4c.1b, 4c.5 and 4c.6
  (each runs `prep_pr_state.py gate-run <name>` for a `host_slot` gate), and
  every gate job whose command runs an all-core test (the runner takes the slot
  itself, so the Step 2.5 and monolith Mitigation 1 jobs carry no slot call of
  their own; only their no-runner fallback runs `gate_slot.py --command`).
- **Busy exit.** When the slot is held, the call waits 160 s, never starts the
  command, and exits 75 with a `CW_GATE_SLOT_BUSY gate=... holder_pid=... --
  did NOT run; re-issue the identical call` line on stderr. The caller re-issues
  the same call (Worker Execution Discipline rule 7, **Gate-slot busy exit**, in
  `auto-dev.md`). It is not a pass, a failure or a timeout, and nothing parks.
  160 s is above the busy-wait guard's repeat window for identical calls and
  below the 180 s a subagent's foreground call may last. A caller gives a slotted
  call a tool `timeout` of at least 200000 ms.
- **Orphan.** If the launcher died while a child still holds the lock, the busy
  exit carries one `CW_GATE_SLOT_ORPHANED` line. It is diagnostic only. Find the
  holders with `lsof ~/.cw/gate-slot.lock` and stop them.
- **Bypass.** A holder older than 2700 s (monotonic clock) no longer blocks: the
  caller's command runs unslotted after one `CW_GATE_SLOT_BYPASSED` line, and the
  old holder is left alone. A fault in the slot's own files (an unwritable
  `~/.cw`, no lock support) also runs the command unslotted, with
  `CW_GATE_SLOT_BYPASSED ... reason=<errno name>`. Only the command's own exit
  status can fail a gate.
- **Off switch.** Create `~/.cw/gate-slot.off` and every run goes direct. A file
  reaches running workers, which an env var does not.
- **Limits.** Waiters have no ordering. A freed slot can sit idle for about 160 s.
  Past 2700 s every waiter bypasses and they run together, as before. Worktrees
  cut before this change, other toolchains' suites, cw-run codex gates, a fix
  agent's own gate runs, wrapper commands such as `make test`, and `-n auto` set
  only in `addopts` run unslotted. Review step 3b's re-run of the test command is
  not slotted.
- **Known limitation:** impl-stage gate 3 and the deferred gate rows are not
  serialized by the slot until #4143 lands; #4143 is the follow-up that slots
  them. Until then they run unslotted and can push a slotted run past 600 s.

## Quality Gate CI Evidence (`quality_gates.ci_evidence`)

Opt-in. Finalize runs the repo's quality gates locally: `/prep-pr` Step 7 on the
create path, and Step 4c.6 on the open-PR reuse path, before arming auto-merge.
A repo whose CI already runs those same gates (often sharded across runners, so
faster than a local single-process run) can declare that. Headless finalize then
trusts CI at the PR's head instead of running the gate locally: on the create
path it opens the PR unarmed. It arms auto-merge once every mapped check is green
at the PR head, or at once when GitHub itself requires the check on the base
branch; otherwise it waits for a while and then parks (`awaiting_ci_evidence`):

```yaml
# .claude/project-config.yaml
quality_gates:
  ci_evidence:
    lint: ci-status            # gate name (as detect-gates prints it) -> CI check name
    tests: [ci-status, e2e]    # a list means every listed check must be green
```

`prep_pr_state.py gate-ci-evidence <gate-name> --pr <N> [--repo owner/name]
[--base main]` prints JSON (`gate`, `skip`, `reason`, `sha`, `checks`, plus
`live_sha` / `live_base` / `pr_state` / `failed_check` when relevant). It also
carries `outcome` (`green`, `pending`, `red` or `local`), `check_state` and
`failed_url`: the aggregate decision over every mapped check, worst first (red,
then pending including a check with no entry yet, then anything else, which is
`local`). It exits 0 for every decision it makes; finalize also treats a non-zero
exit or unparseable output as "run the gate". `skip` is `true` only when all of
these hold:

- the gate has an exact entry in the map (no prefix matching), read from the
  **committed** `.claude/project-config.yaml` on `origin/<base>`, not the working
  tree, so the PR being finalized cannot opt itself in;
- the PR is open and targets `<base>`;
- local `HEAD` equals the PR head read live from GitHub (`gh pr view`), never a
  value cached on a row;
- every mapped check has at least one entry on that exact commit, and every
  entry of that name is a finished success (a check run `completed` with
  conclusion `success`, or a commit status in state `success`).

Everything else is `skip: false`, with `outcome` saying what finalize does next:

- `outcome: local`: the gate runs locally, as it did before this feature.
  Reasons: `pyyaml-unavailable`, `no-map-entry`, `head-unresolved`,
  `ci-signal-unavailable` (`gh` failed, timed out, returned junk, or reported an
  incomplete page), `pr-not-open`, `pr-base-mismatch`, `head-mismatch`, and a
  worst mapped check that is cancelled, skipped, neutral, stale or
  action_required (`check-not-success`).
- `outcome: pending` (`check-missing`, or `check-not-success` with a check that
  is `queued`, `in_progress` or a pending commit status) and `outcome: red` (a
  check that concluded `failure`, `timed_out` or `startup_failure`, or a commit
  status `failure` or `error`): the gate is never run locally and never arms
  auto-merge by itself. Headless finalize parks red as `awaiting_ci_evidence`.
  Pending arms only when the check is proven required (below); otherwise
  finalize waits, then parks.

**Checks required on the base branch.** `ci-reuse-plan` treats a pending or
missing check as covered when GitHub is proven to hold the merge for it. Either
source is proof, and names must match exactly:

- a ruleset that applies to `<base>` requires the check, and the ruleset's
  `current_user_can_bypass` is `never` for the user finalize runs as;
- classic branch protection requires it with `enforcement_level: everyone`
  (administrators included).

A gate is covered only when all of its checks are required. A check you can
bypass does not count, and a list that cannot be read counts as "not required",
so finalize waits instead of arming on a guess. GitHub accepts `skipped` and
`neutral` as passing a required check. A mapped check already known to be
skipped or neutral is never covered, but one that becomes skipped after the arm
lets GitHub merge.

**The wait.** For a pending or missing check that is not proven required,
headless claude finalize listens for the PR's check events with `gh event
listen` (a gh preview feature, `github.com` only) in slices of at most 240
seconds, for at most 30 minutes in all. It re-reads the checks after every slice;
an event alone never arms. When the time is up, or the listener is unavailable,
it parks. Codex finalize never waits: its create path arms only when every
deferred gate is covered by required checks, and parks otherwise.

**Head binding.** The evidence counts for one exact commit, the one passed to
the arm. If HEAD moves first, finalize evaluates again: claude finalize waits or
parks as above, and codex finalize, when its reuse path skipped a gate, reads
`ci-reuse-plan` once at the new head and parks unless every skipped gate is
still green or required there. Codex's create path arms only on required checks,
which hold on any head, so it does not read again. The binding ends with the
arm: a later push by someone with write access stays armed.

**Create path.** `prep_pr_state.py ci-deferral --base <b>` (no PR needed) prints
`{"deferred": [{"gate", "checks"}], "local": [...], "reason": ...}` from the
base branch's committed map and the detected gates. In a headless run,
`/prep-pr` Step 7 sets a per-worktree hold with `prep_pr_finalize.py ci-hold set`,
skips each deferred gate (friction `create_path_gate_ci_deferred: <gate> via
<checks>`), runs the rest, and opens the PR unarmed: the arm seam
(`check-automerge-allowed`, `arm-automerge`) refuses while the hold is in force.
Finalize Step 4d item 2c then arms, waits or parks `awaiting_ci_evidence`
(flavor `deferred`). With no
map, no entry, an unreadable or malformed config, a stale script or any helper
failure, every gate runs locally and the hold is cleared.

**Reuse pass.** After the park, `cw dev-queue requeue <T> -c <C>` re-enters Step
4c.6, which makes one call, `prep_pr_state.py ci-reuse-plan --pr <N> --base
<b>`, and decides for all gates at once: `park` (a red mapped check, a pending
or missing one that is not proven required, or the base branch declares `ci_evidence` but PyYAML is unavailable (`hold_error`, `cause: pyyaml-unavailable`): run nothing locally and arm
nothing while it stands), `skip` (every mapped check green at the PR's live head,
friction `reuse_path_gate_ci_covered: <gate> via <checks>`, or covered by
required checks and not finished, `pending: true` on the entry and friction
`reuse_path_gate_ci_required: <gate> via <checks>`; the gate is skipped) and `run`
(everything else runs locally). A non-zero exit or unparseable output runs
every gate locally (friction `ci_evidence_unavailable: ci-reuse-plan <cause>`).
Interactive finalize keeps the per-gate `gate-ci-evidence` call and never parks;
it only releases a hold on the passing path.

**The hold.** It lives in the worktree's git dir (never in `git status`), is
evaluated by ancestry so it survives later commits on the branch (Step 7
autofix, fix loops, Step 8 remaining changes, the changelog gate), fails closed
when it cannot be evaluated, and is loosened only by finalize right before it
arms (Step 4d item 2c; an interactive or uncovered pass releases it at the end of
Step 4c.6), an empty-array `ci-hold set` from the next headless
Step 7, or by hand: `"$FINALIZE" ci-hold release --repo-path <worktree>`.

`pr.auto_merge: false` declared only on the base branch, and a `no-arm` marker,
are read after the release. Finalize can therefore wait first and be refused the
arm afterwards; nothing merges.

**A mapped check that never reports** (renamed, or skipped by a path filter)
leaves an armed PR open when the check is required: make it report, or correct
the required-checks list. When it is not required it parks every requeue, because there is no timer fallback (ADR-0014). Correct or
remove its `quality_gates.ci_evidence` entry on the base branch (the map is read
from the worktree's `origin/<base>` ref, so it must have fetched the change), or
run the gate by hand and merge the PR yourself, then `cw dev-queue remove`
the row.
Before any direct `gh pr merge`, run `~/.claude/scripts/prep_pr_finalize.py
check-merge-allowed --repo-path <PR repo checkout> --pr <PR number>`. Merge
only if it prints `true` and exits 0. Otherwise leave the PR for a human. Do
not decide from the `.claude/project-config.yaml` in your current directory.
`pr.auto_merge: false` is not an escape: on the PR's base branch or in the main
checkout it keeps the PR unarmed, but it also reserves the merge for a human.

- **Choosing check names.** Map a gate only to a check that really runs that
  gate on the same scope. An aggregate check that the repo requires for merge
  is usually the safest value. A check that is skipped for some changes (draft
  PRs, path filters) never reports or reports skipped; a skipped or neutral
  check runs the gate locally, but one that never reports parks the row (see
  above), so prefer a check that always reports.
- **Names are trusted, not authenticated.** A match is by check name on that
  commit; it does not bind the producer. Any workflow job in the PR's own
  workflow files, or anything that can post a commit status, could report a
  check with the mapped name. Pick a name your required-checks protection
  already treats as authoritative, and do not rely on this feature to defend
  against a PR that rewrites CI.
- **Lookup.** Check runs and commit statuses are queried by name for the PR's
  head commit through `gh api`, not read from the PR's `statusCheckRollup`,
  which `gh pr view` caps at 100 entries.
- **Invalid entries.** Each value must be a non-empty check name or a non-empty
  list of them. A bad entry is skipped with a warning on stderr and does not
  affect its siblings.
- **Requires PyYAML.** Unlike `quality_gates.timeouts`, this map has no
  bare-`python3` fallback. Under an interpreter without PyYAML every gate
  reports `reason: pyyaml-unavailable` and runs locally (fail closed), so a repo
  that opts in should make sure the interpreter that runs `prep_pr_state.py` has
  PyYAML. The `quality_gates.timeouts` scanner ignores this sibling key.
- **Rollout.** Because the map comes from `origin/<base>`, a PR that adds or
  changes it benefits only after it merges.

## Quality Gate Autofix (`quality_gates.autofix`, #3412)

The codex fix loop runs the repo's quality gates before each fix commit. A gate
that fails red can declare an autofix, which is run and then followed by a
re-check of the SAME gate command; see "Post-fix quality gates" for the park
behaviour. Besides the `autofix` field `prep_pr_state.py detect-gates` already
emits for ecosystem-default and bullet-declared gates, a repo can declare one in
`.claude/project-config.yaml`:

```yaml
# .claude/project-config.yaml
quality_gates:
  autofix:
    ruff-check: uv run ruff check --fix src/ tests/
    ruff-format: uv run ruff format src/ tests/
```

- **Matching.** Exact gate name, as `detect-gates` prints it; there is no prefix
  match (unlike `timeouts`). A key naming no detected gate is ignored.
- **Precedence.** A `detect-gates` `autofix` wins over this map.
- **Ecosystem defaults are adopted (#3421).** The `detect-gates` ecosystem
  defaults carry an autofix too: `uv run ruff check --fix .` for the `ruff` gate
  and `npm run lint -- --fix` for the `lint` gate (when `package.json` declares `scripts.lint`). A red lint gate with such a
  default is autofixed and committed in-cycle instead of parking. The safety
  fence below is the only confinement. A repo that wants no autofix declares its
  gates in a `CLAUDE.md` bash block, which carries no autofix (the ecosystem
  defaults then do not apply). There is no per-gate opt-out key; one is a
  possible follow-up.
- **Safety.** The autofix runs only for a `red` failure that left the tree
  alone, must exit 0, must change at least one path, and may change only paths
  the cycle already changed, and may not delete or rename one (#3427); the
  re-check must exit 0 and not dirty the tree. Anything else reverts the
  autofix and parks with the original output. On the codex fix loop and IMPL, a red gate
  that rewrote files with no autofix takes the re-run path instead (#3684); the
  autofix is never run on that path. A gate opted out via
  `quality_gates.accept_hook_rewrite.<gate>: false` (see
  [Quality Gate Hook Rewrite](#quality-gate-hook-rewrite-quality_gatesaccept_hook_rewrite-3689))
  parks on that path instead, as before #3684.
- **Revert.** A revert never deletes a file that was git-ignored on disk before
  the autofix ran, even when the autofix rewrote the ignore rules (#3420). It
  restores the changed paths first; if that fails or leaves the tree different,
  it logs `codex_fix_gate_autofix_revert_incomplete` and falls back to
  `git read-tree --reset -u`, which keeps review artifacts and those ignored
  files, and logs `codex_fix_gate_autofix_revert_fallback outcome=<restored|failed>`
  (#3423). If neither restores the tree the cycle parks `codex_error` with the
  live tree pinned, instead of `codex_fix_gate_failed` over a half-reverted tree.
- **Fail-closed.** A missing, malformed, wrongly-typed or non-UTF-8 file, a
  non-mapping `quality_gates` / `autofix`, and a non-string or blank command all
  mean no config-declared autofix; the gate parks as it does without one. It
  never makes the gate plan unavailable.
- **Scope.** Read by `cw.codex_fix_loop.gate_autofix`, once per gate plan, for
  the codex fix loop (which also runs each autofix before its gate, #3729), the
  codex IMPL quality gates, and the autofix-only proof (#3729; read from the
  default branch, and only plain `ruff check` / `ruff format` commands are
  runnable). The codex FINALIZE gates drop every autofix. `/prep-pr` and
  `detect-gates` do not read it.

This key is unrelated to the `quality_gates:` key removed by #1616 (that one was
never read). `claude-workspace` declares `ruff-check` and `ruff-format`, so a
cycle whose only failure is auto-fixable lint or formatting is fixed and
committed instead of parked.

## Quality Gate Hook Rewrite (`quality_gates.accept_hook_rewrite`, #3689)

The codex fix loop and the codex IMPL quality gates accept a red gate that
rewrote its own touched files (#3684, #3686). That acceptance is the default;
this map opts individual gates out of it.

```yaml
quality_gates:
  accept_hook_rewrite:
    fmt: false   # fmt parks on a hook rewrite, as before #3684
```

- **Default is accept.** Only a YAML `false` opts a gate out. `true`, quoted
  strings such as `"false"`, numbers, null, lists, non-mapping values and a
  malformed file all mean the default. PyYAML also loads unquoted `no` and `off`
  as `false`, so those opt out too.
- **Exact name.** The key is the gate name as `detect-gates` prints it; no
  prefix matching. A key naming no detected gate has no effect.
- **Effect.** An opted-out gate that fails red with a rewrite is parked with
  its original output: `codex_fix_gate_failed` on the fix loop, `impl_failed`
  on IMPL. A declared autofix (`quality_gates.autofix`) still runs as before;
  the opt-out disables only the rewrite re-run.
- **Scope.** Applies to the fix loop and IMPL, which share the gate runner.
  FINALIZE never accepts rewrites, so the config does not affect it.
- **Cannot enable acceptance.** A caller that parks rewrites (FINALIZE) stays
  parking whatever the config says.
- **No log line.** An opt-out writes no `codex_fix_gate_autofix` outcome. The
  park output is the signal.
- **Read once per cycle** by `cw.codex_fix_loop.gate_autofix`. `/prep-pr` and
  `prep_pr_state.py` do not read it; the no-PyYAML timeouts scanner ignores it.

## Test Prepare Step (`tests.prepare`, #2179)

Some projects need one command after a fresh checkout before their tests can
run. Godot, for example, needs its import pass first. Declare it as a single
shell command string under `tests:` in `.claude/project-config.yaml`:

```yaml
tests:
  prepare: godot --headless --path game --import
```

- **Absent by default.** With no `tests.prepare` key, Step 2.5 gate 3 behaves
  exactly as before, and no new code runs.
- **Read from the pushed head.** Gate 3 reads the key from the clean gate
  worktree the branch was pushed to, so the prepare step a branch ships is the
  one that runs at that head.
- **Runs before the claimed test command**, in that worktree, under the same
  shell, `TMPDIR` and tool-call timeout. Its failure is an `impl_failed` setup
  failure that names the command and exit code, never a "claim did not
  reproduce" finding.
- **Fails closed.** A non-string value, a non-mapping `tests:` block or an
  unreadable file blocks gate 3. A blank or null `prepare` means unset.
- **Scope.** Step 2.5 gate 3 and codex IMPL gate 4 read it. `/prep-pr` and
  `detect-gates` do not.
- **Codex IMPL (#3531).** Read before the turn from the default branch
  (`origin/HEAD`, else `origin/<default_branch>`), never from the pushed head
  or the turn's tree. It runs with `bash -c` in the gate worktree before ruff
  and mypy, and only when one of them runs. An unreadable value or a failing
  command parks `impl_failed`. Each gate 4 command has its own `TMPDIR`; there
  is no timeout.

## Worktree Context File (`.claude/cw-context.json`)

Written by `cw` into each DAEMON worktree at spawn time. The Stop hook reads it
to emit `SESSION_COMPLETED` events, and the `/auto-dev` worker reads it for
operational context. All fields are present in every context; optional fields
are `null` when not applicable.

### Always-present fields

- `schema_version` — integer, currently `4`. Increment when the shape changes.
- `session_id` — cw session ID (8-char hex).
- `session_name` — human-readable `<client>/<label>`.
- `client` — client name from `clients.yaml`.
- `purpose` — session purpose string (e.g. `"impl"`; codex stage sessions
  record `"plan"`, `"review"` or `"finalize"`, #3054).
- `ticket_id` — Linear/GitHub issue ID, or `null` for non-ticket sessions.
- `headless` — `true` when spawned by the orchestrator dispatch loop.
- `worktree_path` — absolute, canonicalized path to the worktree root.
- `workspace_path` — the operator's main checkout — the FORBIDDEN path for any
  git mutation from a dispatch worker (guards read it to block `git commit`/
  `push` against the shared checkout, #766). `null` for sessions
  without a client workspace.

### DAEMON task fields (present when `headless: true` and a `TicketTask` exists)

- `attempt` — 1-indexed current attempt number at the moment of spawn. `1` on
  the first spawn (`_claim_next_pending` increments `TicketTask.attempts` before
  calling `spawn_create_impl`); `2` on the first retry, etc.
- `wall_clock_budget_seconds` — always `null` since the process-kill-timeout
  removal (ADR-0014): no session is handed a kill deadline and the
  orchestrator never reaps on elapsed time. The key is retained for
  schema-shape compatibility only.
- `stage_started_at` — ISO 8601 UTC timestamp (`datetime.now(UTC).isoformat()`)
  written at spawn. Workers can use it to compute elapsed time without relying
  on wall-clock calls.
- `expected_sentinel_schema_ref` — pointer to the sentinel schema the worker
  must emit:
  - `command` — `"cw schema show auto-dev-result --format=tldr"`
  - `model` — `"AutoDevResult"`
  - `version` — `4`
- `queue_metadata` — snapshot of the task's scheduling fields at spawn:
  - `scope_hint` — `"small"` | `"large"` | `null`
  - `plan_source` — the task's plan provenance (e.g. `"generated"`,
    `"github_issue_existing"`), carried through from a prior stage's sentinel
    or a `cw dev-queue plan` run; `null` when none is set.
  - `headless_timeout_override` — always `null` (deprecated-inert; the
    per-ticket timeout was removed with the process-kill timeouts).
  - `regressed_into_stage` — stage value | `null` (v3, #1794). Non-null means
    this stage entry was reached via a deliberate backward move.
  - `pending_operator_comment` — bool (v4, #1730). `true` means this entry
    followed a regress and may carry an operator send-back the REVIEW stage
    must treat as a binding adjudication input.
  - `branch` — string | `null` (v17, #2948). The row's recorded git branch
    (`TicketTask.branch`), `null` for a normal row. The auto-dev stage docs
    define `<branch-name>` as this value, else `<feature_branch_prefix>/<ticket_id>`.
  - `plan_return` — object | `null` (v25, #4042). Set while a returned plan waits
    for the operator's signature.
  - `scope_retry` — object | `null` (v25, #4042). The head and base an open
    `retry-original-plan` is bound to, at `impl` only. Both shapes are in
    `docs/headless-contract.md`, "Plan Scope Drift Recovery: Worker Contract".
- `world_state_snapshot` — git context captured at spawn:
  - `origin_main_sha_at_spawn` — SHA of `origin/<default_branch>` at spawn time, or `null` if the git call fails.
  - `origin_main_branch` — the client's `default_branch` (usually `"main"`).
  - `prior_attempts_summary` — compact outcome summaries (status,
    stage_reached, blocker reason/details, friction highlights) of this
    ticket's prior terminal sessions, oldest first; `[]` on the first attempt.

### Example (DAEMON, scope_hint=large)

```json
{
  "schema_version": 4,
  "session_id": "a1b2c3d4",
  "session_name": "my-project/auto-dev-GEN-314",
  "client": "my-project",
  "purpose": "impl",
  "ticket_id": "GEN-314",
  "headless": true,
  "worktree_path": "/path/to/.claude/worktrees/my-worktree",
  "workspace_path": "/home/user/projects/my-project",
  "attempt": 1,
  "wall_clock_budget_seconds": null,
  "stage_started_at": "2026-06-10T14:32:00.123456+00:00",
  "expected_sentinel_schema_ref": {
    "command": "cw schema show auto-dev-result --format=tldr",
    "model": "AutoDevResult",
    "version": 4
  },
  "queue_metadata": {
    "scope_hint": "large",
    "plan_source": null,
    "headless_timeout_override": null,
    "regressed_into_stage": null,
    "pending_operator_comment": false
  },
  "world_state_snapshot": {
    "origin_main_sha_at_spawn": "c2e9096...",
    "origin_main_branch": "main",
    "prior_attempts_summary": []
  }
}
```

## MCP Server Configuration

`cw init` automatically writes `cw-queue-events` and `cw-pr-events` entries into
`<workspace>/.mcp.json`. The files `config/cw-queue-events.mcp.json.example` and
`config/cw-pr-events.mcp.json.example` are templates for wiring outside `cw init`
and are not required when using `cw init`.

`cw-operator` (see [`docs/operator-channel.md`](../docs/operator-channel.md))
is not auto-wired — `cw init` does not write it into `.mcp.json`.
`cw orchestrator-start` wires it per session instead: it writes
`<state_dir>/orchestrator/<session_id>.mcp.json` (same shape as
`config/cw-operator-events.mcp.json.example`, scoped to the session's client)
and passes it with `--mcp-config` plus
`--dangerously-load-development-channels=server:cw-operator`; `cw spawn close`
removes it. That launch is `claude --bg`, and push delivery in it is
unconfirmed (#4031): do not rely on its pushes alone; read
`cw dev-queue tasks -c <client>`. It writes no hook or context files into the
workspace. Copy the example into `.mcp.json` only when every session in the workspace should load
it, and start those sessions with the same dev-channels flag. To attach one
session by hand, see "Attaching one session by hand" in
[`docs/operator-channel.md`](../docs/operator-channel.md). It shares the same
host/port as `cw-queue-events` (no separate `serve` process).

## Managing Configuration

```bash
# Add a new client
cw init my-project --path /path/to/repo

# Add with custom branch
cw init my-project --path /path/to/repo --branch develop

# Interactive setup
cw init

# View current configuration
cw config
```

## Shell Completion

Enable tab completion for client names and commands:

```bash
# Bash (~/.bashrc)
eval "$(_CW_COMPLETE=bash_source cw)"

# Zsh (~/.zshrc)
eval "$(_CW_COMPLETE=zsh_source cw)"

# Fish (~/.config/fish/config.fish)
_CW_COMPLETE=fish_source cw | source
```
