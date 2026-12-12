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
   offered. This reserves a pending role. The operator action starts no
   process and clears no queue gate. After a lost reply, read the ticket
   once for the pending role, brief and claim status. Leave a claimed role
   to its coordinator. If its process was lost, reconcile manually and
   fall back to a fresh full round if delivery remains uncertain.
4. Continue through the existing authorized coordinator. Immediately
   before dispatch it runs
   `cw review workspace reconcile --claim-retry --client acme --ticket ACM-1 --round-id r1`.
   Only a successful claim permits the one launch. Check that the sole
   pending role matches. Follow the returned `retry_brief` and preserve all
   required repo instructions. The coordinator can keep its loaded context.
   Native reviewer session handles are unavailable through this interface,
   so the role runs fresh from the pinned diff and durable evidence.
5. Persist the result or another failure. Reconcile, adjudicate all returns
   and retain every existing review, confirmation and merge gate. A second
   failure stays outstanding. Never treat a grant, claim or role document
   as a verdict.

The workspace binds the checkout, ticket, roster, client configuration,
head, local tracking tip and merge base, project instructions, plan and
ledger. Changes to the original worker session or its instructions
require fresh review. A new operator can use the existing worker scope.
The workspace checks completed document digests again on recovery. Git and
configuration errors, changed inputs, missing evidence and degraded returns
require investigation or a full new review. Keep private review material
and worktree paths out of notifications.
