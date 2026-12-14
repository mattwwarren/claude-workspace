# Recover one native reviewer

Use the [scoped operator](operator-continuity-mcp.md) with a trusted native
loop coordinator and the project's usual review roster. This pilot covers
one malformed or truncated response in an in-progress loop. Independent
confirmation always starts separately over its full required scope.

1. Enable `--review-recovery` when granting the scoped operator access.
   At the ordinary workspace initialization step, opt in **before any
   reviewer runs**. Supply the selected roster unchanged. For example, in a
   synthetic two-role fixture run
   `cw review workspace init --ticket ACM-1 --client acme --round-id r1 --role Code --role Performance`.
   Use a clean feature checkout with both tracking refs current. Verify that
   its merge base matches the review's pinned base. Use the existing full
   path for a delta, alternate base, engine, unsupported harness, or instructions
   or permissions outside the verifiable project inputs.
2. Persist every return with the usual workspace commands. Keep the existing
   single frame-missing re-prompt rule. For a malformed frame use
   `cw review workspace record-failure Performance --reason unparseable_response`.
   Reconcile. When all peers succeeded, pause the coordinator at the
   existing review decision **before** adjudication or closing the round.
   The dedicated park uses blocker reason `agent_block`, stage
   `stage3_review` and details `review_protocol_retry r1 Performance`
   (substitute the exact round ID and failed role). Do not use this signal
   for a prior frame-missing re-prompt, a different blocker or a human gate.
   A terminal round or unbound legacy marker cannot be retrofitted.
3. The active operator reads the ticket and requests `retry_role` only if
   offered. The action calls `requeue_ticket` with the existing admission
   checks, reserves the failed role and returns the ticket to the review
   stage. The normal queue dispatcher starts the replacement coordinator.
   After a lost reply, repeat the same request ID or inspect the ticket once.
   Leave a claimed role to its coordinator. If its process was lost,
   reconcile manually and
   fall back to a fresh full round if delivery remains uncertain.
4. The replacement initializes the workspace with the same `--client` and
   roster and uses the persisted round ID. It claims the role immediately
   before launch with
   `cw review workspace reconcile --claim-retry --client acme --ticket ACM-1 --round-id r1`.
   The claim checks the active grant, queue row and new worker ID against
   the running session and its hook context, then rechecks policy, inputs
   and peer returns before binding the new worker. Only a successful claim
   permits the one launch. Check that the sole pending role matches.
   Follow the returned `retry_brief` and preserve all
   required repo instructions. The coordinator can keep its loaded context.
   Native reviewer session handles are unavailable through this interface,
   so the role runs fresh from the pinned diff and durable evidence.
5. Persist the result or another failure. Reconcile, adjudicate all returns
   and retain every existing review, confirmation and merge gate. A second
   failure stays outstanding. Never treat a grant, claim or role document
   as a verdict.

The workspace binds the checkout, ticket, roster, client configuration,
head, local tracking tip and merge base, project instructions, plan and
ledger. A replacement native coordinator may claim the reserved role
only under the same authority and review inputs. The claim binds subsequent
returns to that worker. A refreshed snapshot must have identical verified
content, including all comments and trust evidence.
The workspace checks completed document digests again on recovery. Git and
configuration errors, changed inputs, missing evidence and degraded returns
require investigation or a full new review. Keep private review material
and worktree paths out of notifications.

## When a claim fails

Stop before launching the reviewer. Inspect the current worker and queue
ownership. If a previous claim might still be running, wait for evidence
of its outcome. Once the coordinator verifies that no launch can return
and the role is still pending, record its actual failure using
`cw review workspace record-failure ROLE --reason REASON`. Then use
`cw review workspace finish --status failed` before starting a fresh
full round under the normal gates. Finishing with an unresolved pending
role alone can reopen the round during reconciliation.

The native executor still starts the Stage 3 command. The brief guides
the single reviewer retry inside that stage. The synthetic cold comparison
does not establish a reduction in full worker startup cost.
