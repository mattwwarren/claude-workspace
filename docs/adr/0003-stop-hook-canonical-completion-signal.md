# Stop hook is the canonical worker-completion signal

**Status:** Accepted
**Driven by:** #147 (inject Stop hook for direct completion signal),
#165 (origin-aware Stop hook + safe `settings.local.json` write),
#176 (Layer 1 transcript backstop + JSONL sentinel detector),
#151 (defer when `background_tasks` pending),
#184 (`cw signal-stop` CLI surface),
#225 (last-result capture for headless DAEMON sessions).
**Builds on:** [ADR-0000](0000-native-supervisor-migration.md) — `claude --bg`
is the daemon-spawn primitive; the wrapper subprocess is no longer in the
process chain for DAEMON-origin sessions.

## Decision

A daemon-spawned worker signals completion by invoking `cw signal-stop` from
a Stop hook that cw injects into the worktree before spawn. The hook is the
canonical signal; the `wrapper.py` sentinel-buffer parse is the legacy
interactive-pane fallback; `reconcile.py`'s crashed-pane sweep is the
catch-all backstop. These three layers MUST be considered in this priority
order — new completion behavior belongs in the Stop hook path.

## Invariant

For every DAEMON-origin Session created by `cw.spawn.spawn_create_impl`:

1. `spawn._write_hook_context` MUST land both files under `<worktree>/.claude/`
   before the daemon is asked to spawn the worker:
   - `settings.local.json` configuring a Stop hook → `cw signal-stop`.
   - `cw-context.json` carrying `session_id`, `session_name`, `client`,
     `purpose`, `ticket_id`, and `headless`.
2. `cw signal-stop` MUST be idempotent. A session already in `COMPLETED`,
   `IDLE`, or `TIMED_OUT` is a no-op.
3. `cw signal-stop` MUST defer (silent return, no state I/O) when the hook
   payload's `background_tasks` list is non-empty. Completing here would
   orphan an in-flight `run_in_background: true` subagent; the Stop hook
   fires again on the next turn boundary once the background work drains.
4. When `cw-context.json.headless == true` AND `origin == DAEMON`, the Stop
   hook MUST NOT transition to `COMPLETED` unless the `<<<AUTO_DEV_RESULT`
   sentinel is present in Claude's session transcript. Under wall-clock
   budget → defer. Over budget → transition to `TIMED_OUT` (loud,
   retry-eligible), revert the owning `TicketTask` from RUNNING → PENDING,
   and `claude stop` the daemon session.
5. For `origin == USER` sessions, the Stop hook transitions `ACTIVE → IDLE`
   only — it MUST NOT emit `SESSION_COMPLETED` (no `TicketTask` to retire)
   and MUST NOT call `native_daemon.stop`. The `_write_hook_context` path
   refuses to clobber a pre-existing `settings.local.json` (raises
   `HookContextConflictError`); USER worktrees may carry user-managed
   settings.

## What this means for callers

- **`cw.spawn`** is the only place that writes `cw-context.json` and
  `settings.local.json` for DAEMON sessions. Any future spawn entry point
  (USER-origin `claude --bg`, future supervisor flows) MUST route through
  `_write_hook_context` with the correct `origin`. Direct
  `settings.local.json` writes outside spawn are forbidden — they break the
  USER-origin safety guarantee.
- **`cw.cli.signal_stop`** is the single entry point for the hook. The
  layered model (idempotency → `background_tasks` defer → USER carve-out →
  headless transcript backstop → COMPLETED transition) is encoded here in
  this order. New completion semantics belong in this function, not in
  callers reading `last_result`.
- **`cw.reconcile`** MUST NOT reap sessions whose status is already
  `TIMED_OUT` (carve-out introduced by #176 Layer 1) and MUST honor parked
  statuses (per [ADR-0001](0001-parked-tasks-pin-their-session.md)). The
  reconciler stays the backstop for genuinely crashed processes; it does
  not race the Stop hook on healthy exits.
- **`cw.wrapper.signal_completed`** remains the buffer-parse fallback for
  interactive panes that still run under `cw run-claude`. DAEMON-origin
  spawns bypass the wrapper entirely (ADR-0000) — wrapper parse never
  fires for them. New work targeting DAEMON sessions MUST NOT depend on
  wrapper-side capture.

## What this means for producers

- The `/auto-dev` skill MUST emit its `<<<AUTO_DEV_RESULT…>>>` sentinel
  before its final agent turn ends. The Stop hook's Layer-1 transcript
  walk (`_parse_sentinel_from_transcript`) reads from
  `~/.claude/projects/<encoded-cwd>/<claude-session-id>.jsonl`; the
  sentinel must be in that JSONL before the turn ends or the budget gate
  trips.
- Any skill that schedules `run_in_background: true` subagents MUST allow
  the parent's turn to end normally — do not `claude stop` from within the
  subagent. The Stop hook's `background_tasks` defer relies on the natural
  turn cycle to fire again once the subagent's result arrives as the
  parent's next turn.

## Consequences

- `<worktree>/.claude/cw-context.json` becomes a per-worktree identity
  artifact that the worker reads from its own filesystem. Worktrees are no
  longer disposable mid-session — clobbering or relocating one breaks the
  Stop hook for that session. Accepted: the worktree was already the
  source of truth post-ADR-0000; the artifact just makes the dependency
  explicit.
- `signal_stop` in `cli.py` is ~210 lines including comments. Each
  deferral / branch covers an independent failure mode (subagent orphan,
  USER-origin noise, headless silent-success) documented inline. Folding
  the branches would couple invariants whose failure modes are unrelated.
- A user who deletes `<worktree>/.claude/settings.local.json` after spawn
  disables the hook for that session. cw treats this as user error:
  reconcile will eventually mark the session CRASHED and revert its
  `TicketTask` to PENDING. No silent recovery, but also no silent wedge.
- For headless sessions, capture of the parsed sentinel into
  `Session.last_result` moved from `wrapper.signal_completed` into
  `signal_stop` itself (#225). Consumers reading `last_result`
  (`consume_completed_sessions`, `/cw-followup`) work unchanged; only the
  capture site changed.

## Amendment (#2226)

The command cw injects is no longer the bare `cw signal-stop`. It is a
POSIX-sh short circuit that lands the *same* call under the *same*
invariants, with the **absolute** path of the worktree's `cw-context.json`
baked in at injection time:

```
[ -f '/path/to/worktree/.claude/cw-context.json' ] || exit 0; cw signal-stop
```

- **Why.** `signal_stop` is already a no-op when no `cw-context.json` is
  found, but it pays a Python interpreter start plus `from cw.cli import
  main` to reach that conclusion — ~250ms, against ~1.5ms for the guard.
  The short circuit is a transport-level concern only.
- **Identity-free, deliberately.** `_write_hook_context` writes the hook and
  the context file together, per worktree, so it already knows the absolute
  path; the guard tests exactly that file and nothing else. It reads no
  environment variable and no ambient cwd. The "Alternatives considered"
  entry below — env vars are not a reliable identity channel under
  `claude --bg` (#133) — is why. A first revision keyed the test on
  `$CLAUDE_PROJECT_DIR` with a hook-cwd fallback; both are ambient, and a
  dispatch worker's cwd legitimately moves during a turn (Step 2.5 runs gates
  inside a detached gate worktree that holds no context file), so when
  neither pointed at the session worktree the guard skipped
  `cw signal-stop` and silently lost the completion signal. The absolute
  path cannot skip a dispatch worker: it is written by the same code that
  spawns the worker.
- **`signal_stop` is unchanged.** The three-layer priority order (Stop hook
  → wrapper sentinel buffer → reconcile sweep), idempotency, the
  `background_tasks` deferral, the USER-origin carve-out and the headless
  backstop all stand as written above. The guard runs *before* the
  interpreter; it cannot alter what the interpreter then does.
- **The hook is worktree-scoped and only worktree-scoped.** A hand-written
  or user-level copy has no worktree path to bake in and is unsupported: it
  applies to every Claude session on the machine, cw-managed or not. The
  guard's job is only to make cw's *own* injected hook cheap for sessions
  that are not cw-managed; `cw doctor`'s `stop-hook-scope` check (WARN, never
  fatal) is what detects a user-level copy and names the file and the line
  to remove. Every doctor check that reads a user-level settings file does so
  through one defensive reader (`cw.claude_settings.read_settings`), so a
  file that is unreadable, not UTF-8, malformed or not a JSON object is a
  WARN naming the file and the failure class — never an exception out of
  `run_doctor`, which would hide the finding on precisely the broken install
  the check exists to diagnose.
- **No migration.** DAEMON-origin spawns blind-overwrite
  `settings.local.json`, so existing cw worktrees self-heal on their next
  spawn. USER-origin worktrees are never modified and keep the unguarded
  command, which still works.

## Amendment (#2382)

The sentinel a headless worker frames in its final message is no longer the
copy cw routes on. Each stage command now ends with `cw result emit -`, which
validates the payload strictly and records it on the session through the
RFC 0012 door (`LastResultSource.EMIT_CLI`); the Stop hook's #536 emit
precedence then takes that recorded result and skips the transcript re-parse.

- **Why.** Every prior sentinel defect the parser learned to coerce (§6 of the
  headless contract) had the same root: the worker validated one JSON and then
  re-typed another into its prose, and the prose was the harvested artifact.
  The #2382 incident — a 62-character copy of a 64-character plan-draft
  fingerprint that re-opened the approval gate on every round — was the same
  bug on a field with no coercion. Recording the validated bytes removes the
  transcription step; strict validation at emit turns the coerced shapes into
  errors the worker fixes and re-runs.
- **Invariant 4 stands, with the emitted result as its first source.** The
  hook still refuses to COMPLETE a headless DAEMON session without a
  sentinel; an emitted `last_result` satisfies that check before the
  transcript walk does. The transcript frame is still emitted and still
  parsed whenever nothing was recorded — a denied or unknown
  `cw result emit`, a worker predating the command, an opencode worker — so
  the three-layer priority order above is unchanged; this amendment only
  names which artifact layer 1 reads first.
- **`cw result emit` stays write-only.** It records `last_result` and nothing
  else: no event, no status transition. The Stop hook remains the sole
  completion-event source.

## Amendment (#2439)

`emit_result_locked` (the RFC 0012 door) now records an audit-only
`session.result_emitted` event on every accepted write, before `save_state`.
The payload carries the actor, a timestamp, the write's source
(`LastResultSource`), the ticket/session/client/lane/stage identity, the
recorded status, and a payload digest -- never the sentinel payload itself.

- **This is not a completion event.** It does not gate, precede, or
  substitute for any status transition, and it carries no
  routing/consumption semantics -- no reconcile, dispatch, or
  attention-monitor consumer reads it (see `docs/events.md`'s
  `session.result_emitted` section and `docs/headless-contract.md` §11.6).
- **The Stop hook remains the sole completion-event source.** Invariant 4
  and the Amendment (#2382) above are unchanged: the hook is still the only
  mechanism that emits a completion event or routes a task. This audit
  record is a narrow, deliberately out-of-band exception -- observability on
  the door's own write, not a second completion signal competing with the
  hook.
- **The audit append is best-effort (#2465).** A failure to append the event
  is logged and the accepted result is still persisted; the audit record is
  never a precondition for `last_result`. Only the append fails open -- a
  state-save failure still raises.

## Amendment (#4034)

Ticket #4034 found a stranded fix session that left no record of why its Stop
returned early. Invariant 3's wording ("silent return, no state I/O") no
longer describes the `background_tasks` deferral path, and this amendment
replaces it.

- **The deferral decision stands.** A Stop with non-empty `background_tasks`
  still defers: it completes nothing, mutates no session and parks nothing.
  The staged-result routing of #2458 is unchanged.
- **The path now records that it returned early.** With nothing staged it
  emits a log line on the pinned stop-hook logger and, only when DAEMON origin
  is proven by one lockless, read-only `sessions.json` snapshot
  (`_peek_session_for_stop`), persists a `session.stop_hook_early_return`
  event with reason `background_tasks_pending`. USER-origin and unknown-origin
  sessions are logged only (see `docs/events.md` for the payload). Recording
  fails open: a read or write failure never changes whether the hook defers.
- **The path was never free of state I/O.** Before this amendment it already
  wrote the `agent_spawn_stamp` snapshot into `cw-context.json` under that
  file's lock (#1947, #2688) and made the lock-free peek for a staged result
  (#2458, a read of `cw-context.json`).
- **Cost.** One extra lockless `sessions.json` read per deferring Stop that
  carries no staged result, accepted in the #4034 plan.

## Amendment (#3967)

A `cw orchestrator-start` session is DAEMON-origin and created by
`spawn_create_impl`, but it is not a worker. Under Invariant 1 as written, its
first Stop completes it at the end of its first turn, and its files make
`cw guard-cwd` block Bash in the main checkout it runs from. This amendment
narrows Invariant 1 and records the consequences.

- **Invariant 1 applies to workers.** For a registered orchestrator
  (`Session.is_orchestrator`, set only by `cw orchestrator-start`),
  `spawn_create_impl` does not call `_write_hook_context`, so no hook or
  context file is injected. Every other DAEMON session, including a
  `cw orchestrate start` binding, still gets both.
- **How an orchestrator ends.** With no Stop hook it never signals its own
  completion. It ends only through an operator command (`cw spawn close`,
  `cw spawn complete` or `cw doctor --reap <SESSION>`) or through the phantom
  sweep once its surface leaves the roster (under `reap_policy`). The Claude
  daemon stopping an idle, unattached session is not a completion signal to cw
  (#4309). Do not restore the hooks for it. Invariants 2 to 5 are unchanged.
- **Removal is the one `settings.local.json` write outside spawn.**
  `cw.spawn_hooks` strips only cw's own entries, and only while
  `cw-context.json` names the session whose files are being removed. Operator
  keys are preserved, so the USER-origin guarantee behind the "writes outside
  spawn are forbidden" rule still holds. The owner is re-read before each
  write; that narrows the race with a new spawn and does not close it, because
  `_write_hook_context` takes no lock and writes the settings before the
  context file.
- **What removes the files.** Stop completion, `cw orchestrator-start` (for a
  terminal owner), and any close that goes through
  `cw.cli.spawn._spawn_close_impl`: `cw spawn close`,
  `cw doctor --reap --routed-session-id <id>` (with no SESSION argument) and
  the routed-result close that `cw dev-queue approve` and `requeue` run. The
  finding-based class-11 `--reap` close
  (`cw.doctor.routed_result_wedge.reap_routed_result_findings`), the general
  `--reap` paths (`_reap_session_by_selector`, the phantom sweep) and
  `cw spawn complete` do not remove them; the next `cw orchestrator-start`
  does, once the owner is terminal. Files whose owner is live, or cannot be
  found, are kept and reported on stderr.
- **The wider tool surface is accepted.** The `cw-orchestrator` agent no longer
  sets `tools:`, so an unattended session that reads `cw-operator` events,
  whose content can originate outside the machine, reaches the operator's whole
  tool surface: every MCP server and connector, Skill, Monitor and unrestricted
  Bash, as far as the operator's permission settings allow. cw injects no
  PreToolUse guard into it (the git-stash, hook-install and host-wide-kill
  guards act only in headless workers, so they did not cover an orchestrator
  before this change either) and pins no per-worktree TMPDIR. The one cw
  setting that narrows the reach is `disallowed_mcp_tools`, which covers MCP
  tools only and is not per client. Per-client worker profiles do not apply to
  orchestrators. The ticket asks for this reach. It is accepted, and no new
  narrowing mechanism is added.

## Amendment (#4597)

A named subagent runs as an in-process teammate. It goes idle instead of
returning and stays in `background_tasks` while the session lives, so under
Invariant 3 as written the worker's session never completes.

- **What now counts as drained.** When a headless session's result is staged or
  already routed, `background_tasks` holds only `type: "teammate"` entries, and
  the harness's job state shows every agent and every background shell
  finished, the Stop hook treats the list as empty: it completes the session
  and stops the daemon worker on that Stop. Two reads at least 2 s apart must
  agree. Any other entry type, any unfinished agent (listed or not), and any
  job state that cannot be read or has an unexpected shape means "working", and
  Invariant 3 applies unchanged. Reconcile has a backstop for what no Stop
  reports (ADR-0006 amendment and ADR-0014 clarification, both #4597).
- **The fields are undocumented.** The Stop payload reads
  `type: "teammate"`, `status: "running"` for an idle and a working teammate
  alike. The evidence is in `~/.claude/jobs/<short id>/state.json`: a `fan[]`
  entry with `kind: "agent"` gains the key `doneAt` when its turn ends and loses
  it when it is woken. The value is `0` for a teammate and epoch milliseconds
  for an ordinary subagent, so only its presence is tested. The backstop also
  reads `tempo`, `inFlight.kinds` and the roster's `status`. All were observed
  on Claude Code 2.1.358 (`tests/fixtures/stop_payload_teammate_capture.json`).
  A Stop that lists a teammate the job state does not show logs
  `idle_teammate_rule job_state_unexpected`, so a harness change is visible.
- **That file holds a credential** under `providerEnv`. cw reads the fields
  above and never logs, stamps, persists or copies the rest.
- **A teammate's own subagent.** When a finished one is resumed with
  `SendMessage` it runs in the background while the teammate reads done.
  Meanwhile the Stop payload holds a `subagent` entry, `fan[]` holds an agent
  entry without `doneAt`, and the roster reads busy. The harness rejects a named
  nested spawn.
- **`SubagentStop` is not a completion signal.** It fired more than once before
  the subagent finished.
- **A teammate's background shell.** It holds the Stop hook through its `fan[]`
  entry. That entry was also seen left open after the shell ended, so the
  backstop ignores shells and relies on the roster status alone to hold off a
  live one (`tempo` read idle in that capture).
- **Not observed.** A directly backgrounded nested launch, a message racing a
  teammate's idle transition, the tmux backend, and models other than haiku. A
  backend that records another `inFlight` kind leaves the backstop inert, and
  the session stays page-only.

## Alternatives considered

- **Continue parsing the wrapper buffer for daemon sessions.** Rejected.
  `claude --bg` runs the worker under the per-user supervisor (ADR-0000),
  so there is no `cw run-claude` in the process chain — the buffer does
  not exist. An out-of-process tail of supervisor stdout was prototyped
  (issue #133) and rejected as fragile under ANSI/streaming edge cases
  later confirmed by #203.
- **Poll `claude agents --json` for completion status.** Rejected as the
  canonical signal: it reports `idle`/`completed`/`failed`, which is
  *liveness*, not *outcome*. It cannot tell `shipped` from `no_op` from
  `blocked` — those live in the sentinel. Used inside reconcile as the
  liveness backstop, but not the primary signal.
- **Pass identity via env vars to the worker instead of `cw-context.json`.**
  Rejected. `claude --bg` does not propagate the caller's environment to
  the supervisor-owned process (issue #133); a filesystem artifact is the
  only reliable channel.
- **Fold the three deferral guards into one.** Rejected. Idempotency,
  `background_tasks`, and headless-budget catch independent failure modes.
  Folding `background_tasks` into the headless backstop, for example,
  would orphan subagents in non-headless DAEMON sessions.

## Referenced by

- #147, #151, #165, #176, #184, #225, #2226, #2382, #2439, #4597, ADR-0002
