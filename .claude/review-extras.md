# Project review rubrics

## Shipped skills and commands carry no internal project state

Files under `.claude/skills/` and `.claude/commands/` ship to every operator and are loaded into every worker's context. Flag as MUST_FIX any line a diff adds or edits there that carries a ticket number (a hash sign followed by digits, a GH-number, or an issue or pull URL), a dated operator note, or an incident narrative ("when X broke on <date>", "added after ...").

State the rule the doc enforces and stop. That history belongs in the commit message and PR description, in `CHANGELOG.md`, in an ADR under `docs/adr/` when the decision is durable, and in the ticket tracker.

`tests/test_shipped_doc_ticket_refs_guard.py` pins each doc's current ticket-reference count and fails when a count rises. Never raise a pin. Untouched legacy references are out of scope for a review.
