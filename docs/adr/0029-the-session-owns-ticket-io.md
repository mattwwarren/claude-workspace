# The stage session reads and posts to its ticket; cw receives an outcome

**Status:** Accepted, amended 2026-12-28 (#4646): the row is the only place a decision binds.
**Driven by:** RFC 0028. Supersedes [ADR-0023](0023-courier-turns.md) and withdraws the tracker-turn and outbox updates to [ADR-0013](0013-agent-delegated-ticket-work.md).

## Decision

A stage session reads its ticket with its own tools and posts its own comments
when it finishes. cw launches no agent to fetch or post on a session's behalf.
cw receives an outcome and holds the human gates. A decision binds only on the
queue row, with one exception: the pre-flight hardening comment. Long prose
belongs on the ticket; the row holds what was decided about it.

cw adds no restriction to a harness that the user did not configure.

The code this replaces is removed in stages. Until RFC 0028 X1 and X2 land, the
courier and the ticket outbox still run for stages that have not moved, under
ADR-0023's invariants.

## Invariants

1. No module under `src/cw/` launches an agent in order to read or write a
   ticket.
2. A session posts only its own work. A failed post never changes a stage's
   status or stands in for the row as the record.
3. A structured output field exists only if cw branches on it. Long text is a
   file the session writes.
4. An approval, resolution, settlement, void or constraint binds only when a
   row command records it, invariant 5 excepted. No newer comment makes an approval stale.
5. One comment binds: the `/harden-ticket` pre-flight resolutions, decided by
   cw code in `src/cw/ticket_snapshot/`. It is unmarked, not reported as posted
   by a session and, on GitHub, written by an owner, member or collaborator.
   RFC 0028 C1 removed the code that granted from other comments.
6. A stored snapshot records what one session submitted. No stage requires one
   to launch, and no decision rests on one.
7. Launch flags, stripped settings, tool denies, environment allowlists and
   refusing hooks appear only when the user's configuration asks for them.
8. Human approval gates, merge gates, and commands that refuse to run inside a
   dispatch worker are authority checks. Invariant 7 does not loosen them.
9. cw's messages to sessions come from the orchestrator and go through the
   session mailbox (ADR-0017). They carry no approval authority.

## What this means for callers

- Stage prompts tell the session to fetch the ticket, pass it to
  `cw ticket snapshot`, post its own comments with the agent marker, and report
  the ids it posted.
  Under [ADR-0030](0030-one-skill-per-stage.md) the shared stage skill
  supplies those instructions after migration. The session still owns
  ticket I/O and only decisions on the row bind.
- `cw dev-queue approve`, `cw dev-queue resolve` and `cw review settle` write
  the row and print comment text. The calling session posts it.
- A new launch site uses the harness's shared builder.
- GitHub keeps two special roles: `gh` supplies author associations, and the
  daemon uses it for pull requests, CI and merges.

## Consequences

- Stages may see different versions of a ticket that was edited between them.
  The approved plan is still frozen by its fingerprint.
- cw does not act on a new comment. The row-side commands are how to steer or
  stop a lane.
- Decisions recorded only in ticket comments stop applying. A lost row is
  derived again.
- Off GitHub the ticket text is still reported by a model. The helper cannot
  detect an omitted comment or altered text. This is the residual trust
  ADR-0023 recorded, without the extra turn.
- A session that forgets the marker and also fails to report the id could post
  a comment that reads as hardening resolutions, if it used that marker.
- The Claude reviewer loads the user's and the checked-out branch's settings,
  hooks included, as other cw workers already do.
- A harness whose sandbox blocks network cannot post through `gh`. The stage
  completes and says so.
- Shared-stash and host-wide-kill mistakes are no longer refused by a hook.
  Prompts still advise against them.

## Alternatives considered

- **Harden the courier.** Rejected: a model remains the only witness.
- **A cw client for each tracker.** Rejected by ADR-0013, and still is.
- **Queue comments for the next agent to post.** Rejected: one session would
  carry another's words, and a parked ticket has no next agent.
- **Opt-in guards.** Rejected: cw would still maintain a permission system
  beside the harness's own.

RFC 0028 lists the full set.

## Referenced by

- RFC 0028, ADR-0013, ADR-0017, ADR-0023
