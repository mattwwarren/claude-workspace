# The stage session reads and posts to its ticket; cw receives an outcome

**Status:** Accepted
**Driven by:** RFC 0028. Supersedes [ADR-0023](0023-courier-turns.md) and withdraws the tracker-turn and outbox updates to [ADR-0013](0013-agent-delegated-ticket-work.md).

## Decision

A stage session reads its ticket with its own tools and posts its own comments
when it finishes. cw launches no agent to fetch or post on a session's behalf.
cw receives an outcome, decides which comments carry authority, and holds the
human gates.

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
4. Only cw code decides that a comment binds, under the rules in
   `src/cw/ticket_snapshot/_binding.py`. Off GitHub, the author id must be in
   `operator_ids`. If a session never submits the ticket to the helper, nothing
   new binds from it, and off GitHub an earlier plan approval is not carried
   forward. Claude-native stage docs apply these rules in prose until RFC 0028
   H1 moves them onto the helper.
5. A comment id a session reports posting can only make cw more cautious. It
   counts as agent-marked where the marker denies a grant (an approval, a
   resolution, an answer to a park item), and it never cancels a constraint or
   an objection.
6. A stored snapshot records what one session submitted. No stage requires one
   to launch, and off GitHub no stage is skipped because of one.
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
- `cw dev-queue approve`, `cw dev-queue resolve` and `cw review settle` write
  the row and print comment text. The calling session posts it.
- A new launch site uses the harness's shared builder.
- GitHub keeps two special roles: `gh` supplies verified author logins, and the
  daemon uses it for pull requests, CI and merges.

## Consequences

- Stages may see different versions of a ticket that was edited between them.
  The approved plan is still frozen by its fingerprint.
- cw does not pick up a new comment partway through a stage, and after planning
  it does not see an objection that no session submitted. The row-side commands
  are how to steer or stop a running lane.
- Off GitHub the ticket text and author ids are still reported by a model. The
  helper cannot detect an omitted comment, altered text or a wrong author id.
  This is the residual trust ADR-0023 recorded, without the extra turn.
- A session that forgets the marker and also fails to report the comment id
  leaves a comment that reads as the operator's. Codex lanes had cw append the
  marker, so this risk is new for them.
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
