# How cw splits a ticket

When a dispatcher works a ticket, each stage runs in its own session:

```text
/harden-ticket <id>      optional, before dispatch: settle open questions on the ticket

clients.yaml -> pipeline.stages + pipeline.executors   (per client; a lane can override)

ticket -> [PLAN] -> [IMPL] -> [REVIEW] -> [FINALIZE]

  each box = one fresh, short-lived session with its own model and backend
             (claude-native | codex | opencode), in the same worktree for the ticket
             OpenCode has no FINALIZE stage

result -> PR open; auto-merge armed only where the repository permits it
          (new setups: off; an existing setup with no `pr.auto_merge` key still allows it)
```

Stages share no conversation. They hand over through:

1. **Ticket comments:** the plan, decisions and findings. This is the lasting record.
2. **`.cw/` in the worktree:** working detail that git ignores. It is safe to lose.
3. **The stage result:** JSON that cw validates against a schema.

**How a ticket advances.** The stage writes its result, and cw validates and records it
when the session stops. The ticket then goes back to PENDING at the next stage, and the
next dispatch tick claims it like any other ticket, within the lane's limits.

**Gates.** A stage can park the ticket instead of advancing it, for example on an open
question, a plan approval or a review approval. The operator session answers. It asks a
person only about product or scope choices, and about the stops that person turned on.

**Why split:**

- Each stage starts with fresh context.
- Each stage can use a different model.
- A stage can be run again without repeating the others.
- Gates sit between stages.
- The board shows every lane by stage.
- Scheduling needs no knowledge of stages.

Guided mode is different: it runs its five phases in one session. Intake is one of those
phases, but it is not a dispatch stage.

`/auto-dev` numbers its own steps Stage 0 to Stage 5. Those are not the dispatch stages
above.

```text
Stage 0: Intake          ← fetch ticket, resolve tracker, origin sync check
Stage 1: Plan            ← draft or validate plan, ambiguity scan, spec+soundness review
Stage 2: Implement       ← spawn impl agent in worktree, push branch
Stage 3: Review          ← spawn review agents, adjudicate findings, fix loop (≤5 cycles)
Stage 4: PR Creation     ← merge gate check, create PR, arm auto-merge where permitted
Stage 5: CI Wait         ← skipped headless (orchestrator concern)
```

For the design behind this, see [Architecture](../ARCHITECTURE.md) and the
[decision records](adr/README.md).
