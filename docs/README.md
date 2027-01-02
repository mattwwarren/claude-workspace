# cw documentation

Every page in this directory, grouped by who it is for. New to cw? Start with the
[README](../README.md), then [work one issue](work-one-issue.md).

A pull request that adds a file under `docs/` adds a line here.

## Use cw

- [Installing cw](INSTALL.md): install, upgrade, roll back and troubleshoot. For a
  checkout you can change, see [For Development](INSTALL.md#for-development).
- [Work one issue](work-one-issue.md): the guided path, from registering a repository to
  an open pull request
- [Recipes](recipes.md): files, commands, expected output, stop, recovery and rollback for
  each path
- [Command reference](command-reference.md): every command, skill and ticket status
- [Migrating from cw 0.x to 1.0](MIGRATION-0.x-to-1.0.md): what changes for a 0.x install
- `cw guide`: the operator guide for your installed version

## Run a queue

- [Dispatch runbook](dispatch-runbook.md): running a queue in detail
- [Configuration reference](../config/CONFIG_REFERENCE.md): every setting
- [Operator channel](operator-channel.md): the events that need an operator, sent to your
  session
- [PR channel](pr-channel.md): pull request changes, sent to your session
- [Session disposition](session-disposition.md): reading how a session ended
- [Diagnostics retention](diagnostics-retention.md): what cw saves when an executor fails,
  and where
- [Scoped operator MCP](operator-continuity-mcp.md): granting an operator session access
  to one client and ticket
- [Recover one native reviewer](operator-review-recovery.md): a pilot for a malformed or
  truncated reviewer response

## Develop and release cw

- [Contributing](../CONTRIBUTING.md): from a checkout to a pull request
- [Set up a development checkout](INSTALL.md#for-development)
- [Python patterns](../PYTHON-PATTERNS.md): coding standards
- [Architecture](../ARCHITECTURE.md): how cw is built
- [How cw splits a ticket](how-cw-splits-a-ticket.md): stages, handover and gates
- [Event bus](events.md): how cw records and reads events
- [Release playbook](release-playbook.md): from an accepted RFC to a shipped release
- [Codex live session smoke](codex-live-session-smoke.md): a manual probe of the Codex CLI
- [Roadmap to 2.0](roadmap-2.0.md): what the 2.0 release is for
- [Vision](vision.md): the principles behind cw

### Decision records

The [decision record guide](adr/README.md) says when to write one. Copy the
[template](adr/template.md) to start.

- [0000](adr/0000-native-supervisor-migration.md): Migrate session lifecycle from wrapper +
  multiplexer to `claude --bg` + supervisor
- [0001](adr/0001-parked-tasks-pin-their-session.md): Parked tasks pin their Session
- [0002](adr/0002-blocker-retry-policy-pair.md): Blocker carries an explicit retry policy
- [0003](adr/0003-stop-hook-canonical-completion-signal.md): Stop hook is the canonical
  worker-completion signal
- [0004](adr/0004-stage-events-on-orchestrator-bus.md): Stage-transition events on the
  orchestrator event bus
- [0005](adr/0005-single-state-lock.md): All `sessions.json` mutations go through a single
  state lock
- [0006](adr/0006-reaping-is-gated-by-an-authority.md): Reaping is gated by an authority,
  not automatic
- [0007](adr/0007-reconcile-cadence-and-ownership.md): Reconcile cadence and ownership:
  on-demand, ticker, or daemon primary runner
- [0008](adr/0008-tracker-resolution-is-a-typed-seam.md): Tracker resolution is a declared
  descriptor, not bespoke code
- [0009](adr/0009-branch-absence-is-diagnostic-not-completion.md): Branch-absence is a
  diagnostic signal, never a completion signal
- [0010](adr/0010-live-dashboard-extends-orchestrate-watch.md): The live work dashboard
  extends `cw orchestrate watch`, not a new surface
- [0011](adr/0011-ticket-status-transitions-through-one-seam.md): TicketTask status
  transitions go through a single seam
- [0012](adr/0012-cw-never-grants-github-review-approvals.md): cw never grants a GitHub
  review approval
- [0013](adr/0013-agent-delegated-ticket-work.md): Provider-portable ticket work is agent
  work; cw keeps one GitHub-only programmatic client
- [0014](adr/0014-timers-never-destroy-work.md): Timers never destroy work
- [0015](adr/0015-voided-finding-suppression-is-content-anchored.md): Voided-finding
  suppression is content-anchored, never positional (superseded by RFC 0028 D-19)
- [0016](adr/0016-ledger-claim-matching-is-gated-and-measured.md): Ledger claim matching
  ships gated and measured, never on by default
- [0017](adr/0017-session-inbox-and-resume-trigger.md): A session's inbound channel is a
  durable mailbox plus a paused-only resume trigger
- [0018](adr/0018-codex-runs-as-a-detached-local-liveness-job.md): Codex runs as a
  detached, local-liveness-tracked job
- [0019](adr/0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md): Locks form a
  ranked hierarchy, re-entry is an error, and nothing runs a subprocess under
  `sessions_lock`
- [0020](adr/0020-the-operator-is-the-orchestrator-session.md): The operator is the
  orchestrator session; a human is escalated to only for product or scope forks
- [0021](adr/0021-claude-confirm-spend-is-uncapped-by-decision.md): The Claude confirm
  round's spend is uncapped by decision
- [0022](adr/0022-a-clean-default-branch-merge-never-causes-a-review.md): A clean
  default-branch merge never causes a review; merge at most once, only on conflict
- [0023](adr/0023-courier-turns.md): The outbox drain posts MCP tracker writes through
  courier turns
- [0024](adr/0024-merge-target-and-trust-root-are-different-things.md): The merge target is
  not the trust root
- [0025](adr/0025-supervised-dispatch-reexec.md): A supervised dispatch loop re-execs onto
  new code at an idle point on SIGHUP
- [0026](adr/0026-new-pr-workflows-leave-merging-to-a-human.md): New PR workflows leave
  merging to a human
- [0027](adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md):
  Training approvals apply once, and the dispatcher enforces stage stops
- [0028](adr/0028-one-dispatcher-per-state-directory.md): One dispatcher per state
  directory
- [0029](adr/0029-the-session-owns-ticket-io.md): The stage session reads and posts to
  its ticket; cw receives an outcome
- [0030](adr/0030-one-skill-per-stage.md): One skill owns each stage's procedure

### RFCs

Design proposals for larger changes. Copy the [template](rfcs/TEMPLATE.md) to start.

- [0001](rfcs/0001-native-session-backend.md): Native session backend
- [0002](rfcs/0002-orchestrator-on-agent-sdk.md): Orchestrator on Agent SDK + Channels
- [0003](rfcs/0003-native-worktree-isolation.md): Native worktree isolation
- [0004](rfcs/0004-work-lanes-queue-redesign.md): Work Lanes: Per-Focus Queues & Tunable
  Concurrency
- [0005](rfcs/0005-staged-pipeline-heterogeneous-executors.md): Staged Pipeline &
  Heterogeneous Executors
- [0006](rfcs/0006-review-system-in-cw.md): The Review System Lives in `cw` (Deterministic
  Brain), Skill Keeps Judgment
- [0007](rfcs/0007-sprint-observability-operator-gates.md): Sprint Observability + Operator
  Gates
- [0008](rfcs/0008-orchestrator-push-channel.md): Orchestrator Push Channel: Event-Complete
  Transitions, Liveness Signals, and the Operator Attention Filter
- [0009](rfcs/0009-gate-recipe-automation.md): Gate-Recipe Automation (auto-approve clean
  plans & reviews)
- [0010](rfcs/0010-native-review-monitor.md): Native Review-Monitor (PR-attention reactor
  on the cw event bus)
- [0011](rfcs/0011-availability-and-counterparty-aware-holding.md): Availability- &
  Counterparty-Aware Holding
- [0012](rfcs/0012-unified-result-publishing.md): Unified result publishing: one door,
  per-backend harvest authorities
- [0013](rfcs/0013-retire-interactive-session-surface.md): Retire the Interactive Session
  Surface
- [0014](rfcs/0014-codex-runs-as-a-detached-job.md): Codex Runs as a Detached Job
- [0015](rfcs/0015-epic-intake-one-plan-many-tickets.md): Epic Intake: One Plan, Many
  Tickets
- [0016](rfcs/0016-adopt-an-open-pr.md): Adopt an Open PR into the Pipeline
- [0017](rfcs/0017-repo-review-engine.md): Repo Review Engine, Sign-off Attestation and
  Accepted Debt
- [0018](rfcs/0018-backend-stage-parity.md): Backend stage parity: codex on every lane, one
  contract source
- [0019](rfcs/0019-role-bindings-and-harness-adapters.md): Role bindings and harness
  adapters: cw as a harness of harnesses
- [0020](rfcs/0020-epic-delivery-on-a-base-branch.md): Epic delivery on a base branch:
  build the feature, land it once
- [0021](rfcs/0021-worker-ask-and-wait.md): Worker ask-and-wait: a plan-stage worker asks
  its orchestrator without ending its turn
- [0022](rfcs/0022-worker-context-cost.md): Worker context cost: measure it, narrow it,
  stop it regrowing
- [0023](rfcs/0023-operator-continuity.md): Operator continuity and context reuse
- [0024](rfcs/0024-stage-local-recovery.md): Stage-local recovery: settle failures where
  they happen
- [0025](rfcs/0025-one-review-engine-skill.md): One review engine skill for every harness
- [0026](rfcs/0026-guided-autonomy.md): From guided issues to autonomous dispatch
- [0027](rfcs/0027-one-config-surface.md): One config surface: layers, presets, one
  directory
- [0028](rfcs/0028-the-session-owns-ticket-io.md): The session owns ticket I/O
- [0029](rfcs/0029-one-review-loop.md): One review loop
- [0030](rfcs/0030-one-skill-per-stage.md): One skill per stage

## Agent-facing contracts

These files are written for agents. A person does not need them.

- [CLAUDE.md](../CLAUDE.md): project instructions, including the quality gates
- [AGENTS.md](../AGENTS.md): the entry point for agents that read that file
- [Headless contract](headless-contract.md): the result schema for a headless run
- [Event channel wire contract](event-channel-wire-contract.md): what a channel consumer
  receives
- [Skill prompts](../.claude/skills/), [command prompts](../.claude/commands/) and
  [agent prompts](../.claude/agents/)

## Records

These pages are history, not instructions. Each one describes cw on the date it was
written, and later releases may differ.

### Audits

- [Dead code audit](cleanup.md) (undated)
- [Review-recipes lesson index](review-recipes-lessons.md) (undated): where each lesson
  from the retired review monitor went
- [Token attribution](token-attribution-2026-08.md) (2026-08): where input tokens go in cw
  sessions
- [Skills catalog budget](skills-catalog-budget-2026-11.md) (2026-11): how Claude Code
  trims the skill list
- [Stage doc rule inventory](stage-doc-rule-inventory-2026-12.md) (2026-12): ticket-cited
  rules in the stage docs ([data](stage-doc-rule-inventory-2026-12.yaml))
- [Harness audit](rfc-0026-s1-harness-audit-2026-12.md) (2026-12): native features and
  review rules on each harness, RFC 0026 S1
- [Command inventory](rfc-0026-s2-command-inventory-2026-12.md) (2026-12): commands the
  documentation names, RFC 0026 S2
- [Conformance audit](rfc-0026-s4-conformance-audit-2026-12.md) (2026-12): RFC 0026 S4
  ([data](rfc-0026-s4-conformance-audit-2026-12.json))
- [Conformance re-audit](rfc-0026-a5-conformance-audit-2026-12.md) (2026-12): RFC 0026 A5
  ([data](rfc-0026-a5-conformance-audit-2026-12.json))

### Rehearsals and baselines

- [Guided single issue rehearsal](rfc-0026-a2-guided-rehearsal-2026-12.md) (2026-12): RFC
  0026 A2
- [Release rehearsal](rfc-0026-a4-release-rehearsal-2026-12.md) (2026-12): RFC 0026 A4
- [Operator exit and live delivery](rfc-0026-b4-operator-delivery-2026-12.md) (2026-12):
  RFC 0026 B4
- [Session inbox live run](rfc-0028-o1-live-run-2026-12.md) (2026-12): RFC 0028 O1
- [Start-context baseline](start-context-baseline-2026-12.md) (2026-12): RFC 0022 M3
- [Review spend after delta review](review-spend-2026-12.md) (2026-12): RFC 0022
- [Sprint flow baseline](rfc-0024-m0-baseline-2026-12.md) (2026-12): RFC 0024 M0
  ([data](rfc-0024-m0-baseline-2026-12.json))
- [Plan rule bar replay](rfc-0024-p9-replay-2026-12.md) (2026-12): RFC 0024 P9
  ([data](rfc-0024-p9-replay-2026-12.json))
- [One native reviewer retry](review-retry-pilot.md) (undated): an offline simulation of
  the retry cost

### Spikes

- [`claude --bg` wakeup drop](spikes/claude-bg-wakeup-drop-findings.md) (2026-08-18): why
  some background sessions never woke

### Old plans and specs

- [Event inbox robustness and compaction plan](superpowers/plans/2026-05-30-event-inbox-robustness.md)
  (2026-05-30)
- [Single state lock plan](superpowers/plans/2026-05-30-single-state-lock.md) (2026-05-30)
- [Sprint buildout plan](superpowers/plans/2026-07-13-sprint-buildout.md) (2026-07-13)
- [Sprint buildout design](superpowers/specs/2026-07-13-sprint-buildout-design.md)
  (2026-07-13)
- [Token attribution plan](superpowers/plans/2026-08-10-token-attribution.md) (2026-08-10)
- [Token attribution design](superpowers/specs/2026-08-10-token-attribution-design.md)
  (2026-08-10)
