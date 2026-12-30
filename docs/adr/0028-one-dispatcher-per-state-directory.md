# One dispatcher per state directory

**Status:** Accepted
**Driven by:** #4447 (RFC 0026 decision D-1)

## Context

RFC 0026 lets clients on one machine work in different ways, which invites a
dispatcher per client. #4447 asked whether existing ADRs already rule that out.

D-1 coverage verdict: ADR-0005 and ADR-0019 do not cover it.

- ADR-0005 governs writes to `sessions.json` under the state lock. It says
  nothing about how many dispatch loops may run.
- ADR-0019 lists `config.dispatch_loop_lock` as an unguarded, process-lifetime
  singleton taken with `LOCK_NB`. That describes how the lock behaves, not the
  rule that one dispatcher serves a state directory.
- ADR-0025 invariant 4 constrains only the supervisor.

The code already enforces the rule. `run_dispatch_loop` takes the lock before
its loop body, and that body holds the only `dispatch_tick` call in `src/`.

## Decision

One dispatch loop serves a state directory, whichever clients it serves.
Clients differ by their settings, not by having their own dispatcher.

## Invariant

1. At most one dispatch loop holds a `STATE_DIR`, including a single
   `cw dev-queue run --once` tick.
2. Per-client differences come from lane and client settings, never from extra
   dispatchers.
3. `--force` is an explicit bypass, only to override a wedged or foreign
   holder. The operating session, including the orchestrator, may pass it as an
   explicit command after confirming that condition. A headless worker, timer,
   supervisor or recipe never does. No doc, skill or recipe uses it to run
   concurrent loops.

## What this means for callers

- `src/cw/config.py`: `dispatch_loop_lock` stays one lock per `STATE_DIR`, with
  no client in its key.
- `src/cw/dispatch/loop.py`: every tick runs inside the locked loop body.
- `src/cw/cli/dev_queue/run.py`: `run` and `serve` share the lock, and
  `--client` narrows what a loop works on without changing the lock.
- `src/cw/dispatch_supervisor.py`: restarts a child only after the previous one
  has exited.
- Setup and operator docs: teach lane and client settings for mixed clients.

## Current state and enforcement

The rule holds today, except where someone passes `--force`, which logs a
warning.

- `tests/test_dispatch_loop_lock.py` pins that a second holder is refused and
  that a killed holder leaves no stale lock.
- `TestRunDispatchLoopSingletonLock` in `tests/test_dispatch.py` pins that
  `--once` is refused while the lock is held, and that `--force` warns.
- Who may pass `--force` is a review rule. No test enforces it.

## Relation to other ADRs

- **[ADR-0005](0005-single-state-lock.md)** is a separate lock and a separate
  concern, and is unchanged.
- **[ADR-0019](0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md)**
  is consistent. The dispatch-loop lock stays unguarded and process-lifetime.
- **[ADR-0025](0025-supervised-dispatch-reexec.md)** invariants 1 and 4 are
  consistent. The supervisor neither takes the lock nor passes `--force`.
- **[ADR-0020](0020-the-operator-is-the-orchestrator-session.md)** is applied,
  not amended. Its invariant 1 decides who counts as the operating session.
- **ADR-0011, ADR-0012 and ADR-0014** are not touched.

The three ways of working (one issue, managed queue, connected) stay in RFC
0026 and the 2.0 roadmap. They are recipes, not architecture.

## Consequences

- A loop scoped to one client blocks a separate tick for another client on the
  same state directory. Serving both takes one unscoped loop with lane
  settings.
- One loop is a shared point of failure for every client it serves.

## Alternatives considered

- **A dispatcher or lock per client.** Rejected: loops keep per-process state,
  such as deduplication sets and usage-limit windows, that diverges when two
  run against one queue.
- **Routine `--force`.** Rejected: it brings back the same divergence, and two
  loops can start two workers in one worktree.

## Referenced by

- #4447, #4419, #4420, #4423, RFC 0026 (D-1), ADR-0027
