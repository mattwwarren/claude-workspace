# Scoped operator MCP

Install the MCP extra and start the existing `cw queue-channel serve` service
for push. A trusted launcher supplies the current grant through
`CW_OPERATOR_TOKEN` in the proxy process environment. Keep credentials out
of prompts, tool arguments, checked-in configuration and logs.

## Grant and handoff

The local launcher selects a configured client and ticket. Resolve a tracker
link to that scope before calling cw. Generate a fresh random secret with
at least 32 bytes of entropy for each grant. Inject it into the environment
of the grant command and its single proxy process through the host's secret
manager. Never share it with the model or a different operator. For example,
with the environment already set, run

```sh
cw dev-queue continuity grant ACM-1 -c acme --review-recovery
cw dev-queue continuity view ACM-1 -c acme
```

Omit `--review-recovery` for ordinary dispatch. Add `--no-outcomes` to
suppress completed and cancelled notifications. Grant again with a new
secret and the desired flags on handoff or policy change. The grant is
local to the cw state directory. A host account with direct filesystem
and CLI access is trusted. Do not give an untrusted MCP client shell access
to that account. The proxy has no grant tool.

Use `cw dev-queue continuity enqueue ACM-1 -c acme --revision REV --request-id ID`
with the revision from the view and a stable ID for the incoming request.
The queue retains routing, lane admission and worker selection. For the
[one-role recovery pilot](operator-review-recovery.md), substitute
`retry_role` only when the view offers it. Never treat a queue completion
as proof of a release or live validation. Use the existing review and
release checks.

## Adapter selection

Configure a single stdio server for the granted scope. This synthetic example
uses the default tools adapter.

```sh
cw operator-channel continuity --client-id acme --ticket ACM-1
```

Call `ticket_view` with the ticket ID. For an allowed action, pass that
ticket, its current revision, a request ID and the action (`enqueue` or
`retry_role`) to `ticket_action`. Repeat the same arguments after a lost
response. On `stale_revision`, inspect the ticket again. Tool calls cannot
grant or transfer authority.

| Adapter | Idle delivery | Verification |
| --- | --- | --- |
| Default tools, including Codex | Unsupported. Use manual inspection. | Simulated MCP client, persisted queue and duplicate enqueue |
| `--adapter claude` | Requires an explicitly enabled Claude channel. | Claude handshake fixture and idle protocol receiver, including a local HTTP/SSE outcome test. Live model wakeup unverified. |

For handoff, rotate the grant and start the replacement proxy with the new
secret. Disconnect the old proxy. Each delivery and action checks ownership
again. The original broad `operator-channel proxy` command remains a separate
feed. Disable it for sessions that should receive only scoped alerts.

The scoped proxy subscribes before reconciling outstanding decisions and
requested outcomes. Routine progress and link notices cause no model turns.
Connection retries use backoff. The proxy performs no scheduled status
checks. An interrupt contains the client, ticket, revision and reason.
Read supporting evidence on demand. Delivery records acceptance by the MCP
output stream. A model acknowledgment is unavailable, so inspect the ticket
after an ambiguous disconnect. Replaying an action with its original request
ID protects against duplicate dispatch.

## Synthetic chat recovery

Run `pytest tests/test_operator_mcp.py::test_chat_link_to_mcp_recovery`
with the MCP extra. The fixture uses an isolated queue, a temporary Git
repository, scripted SSE input and two simulated chat sessions. Both grants
permit review recovery.

| Observation | Count |
| --- | ---: |
| Enqueue submissions / queue rows | 2 / 1 |
| Completed reviewer returns retained at handoff | 5 |
| Scheduled status calls while idle | 0 |
| Replacement receiver interrupts | 1 |
| Explicit MCP views at enqueue, interrupt and reviewer return | 3 |
| Retry submissions / successful reviewer claims | 2 / 1 |
| Valid reviewer returns after the simulated retry | 6 |
| Queue approvals | 0 |

The replacement session can report that all six responses are present and
the ticket remains in review. Queue re-entry uses the normal requeue checks.
The fixture simulates the next native worker launch. The simulated reviewer supplies a valid document
with no findings. This fixture measures protocol recovery. No hosted model
ran, so model turns, token usage and seeded blocker detection are unmeasured.
