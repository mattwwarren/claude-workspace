# RFC 0028 — The session owns ticket I/O

## Amendment 2026-12-28: the row is the only place a decision binds

Decided by the maintainer in #4646, after waves 0 and 1 had merged. It revises D-4, D-5, D-6 and D-8, adds D-19 to D-21, adds ticket C1, and narrows P1 to P4 and V1. Where a shipped ticket below (H1, H2, H3, P5) describes comments that bind or are read back, this amendment replaces it; C1 removes that code.

- An approval, a resolution of a parked row, a settlement, a void or a constraint binds only when a row command records it, the hardening comment below excepted.
- One comment still binds: the `/harden-ticket` pre-flight resolutions. It is part of the ticket's specification, written before any row exists, and it outlives the row.
- Long prose belongs on the ticket. The row holds the short state that says what was decided about it.
- The tracker is not a second copy of cw's state. A lost row is derived again: plan again, approve again.

## Summary

A stage session reads its ticket with its own tools, does its work, and posts its own comments when it is done. cw receives an outcome: a status, identifiers, short summaries and the paths of files the session wrote. cw keeps what needs no agent: the queue row, human gates, GitHub pull request facts, and the code that decides which comment is the pre-flight resolutions.

This removes the courier, the `codex exec` turn cw launches off GitHub to fetch a ticket or post a comment. It also removes the outbox that queues ticket comments, the fields that make a session return prose so cw can post it, and the restrictions cw adds to a harness that the user did not configure. Codex stages get one launch builder, which inherits the user's configuration, MCP servers included.

The outbox was meant to let the orchestrator coordinate with active sessions, and nothing more. That is the only messaging job cw keeps. It uses the session mailbox that already ships, and live delivery may depend on MCP or plugin infrastructure.

[ADR-0029](../adr/0029-the-session-owns-ticket-io.md) records the standing decision. This RFC carries the design, the migration and the tickets.

## Motivation

**cw does the model's reading for it.** Off GitHub, a stage that needs current ticket text launches a second agent, asks it to copy the ticket into a document, and stores that document under a digest. The stage's own agent could have read the ticket. The digest proves that the stored bytes did not change. It does not prove they match the ticket, because a model reported them (ADR-0023 records this as residual trust).

**The helper half already ships.** `cw ticket snapshot --from-json -` takes a document an agent fetched and decides which comments bind (`src/cw/cli/ticket.py:95`). Claude-native stages use it. Only the codex lane needs a courier, because cw switches off that lane's MCP servers.

**cw switches those servers off itself.** The PLAN, IMPL and FINALIZE launches disable the user's other MCP servers (`src/cw/codex_plan/_argv.py:92`, `src/cw/codex_impl/_argv.py:59`, `src/cw/codex_finalize/_argv.py:54`), while the REVIEW launch inherits the user's configuration (`src/cw/codex_review/_roles.py:156`). That is a bug, and it leaves two launch policies for one harness. ARCHITECTURE.md principle 17 already says cw adds no such layer.

**Structured output carries prose for cw to post.** The PLAN document returns the whole plan as `plan_markdown` (`src/cw/codex_plan/_result.py:126`). FINALIZE returns `pr_body` (`src/cw/stage_verification/finalize_result.py:129`). REVIEW returns findings that cw renders into a comment. cw then queues that text, leases it, launches another agent to post it, and launches more turns to check the post. `src/cw/tracker_io/`, `src/cw/outbox/` and `src/cw/outbox_drain.py` together hold more than 5,000 lines of this.

**Worker guards are a losing race.** cw installs hooks that refuse shell commands by pattern: `git stash`, `pkill`, `sleep` loops, background tools, subagent shapes. Open follow-ups list forms they miss (#4159) and normal work they refuse (#4288). Every harness has its own permission system, and cw will always be behind it.

## Design

One rule covers posting: **a session posts its own work when it finishes, and nobody posts on its behalf.** One rule covers structured output: **a field exists only if cw branches on it.** Text that a later session needs goes in a worktree file that the first session writes.

### What cw does with no agent running

The dispatcher schedules rows, polls pull requests and CI through `gh`, evaluates gate recipes, enforces stage stops, arms merges and records events. None of that needs ticket text. No dispatch tick reads or writes a ticket on any tracker except GitHub, where `gh` calls stay as they are. A gate recipe records its release on the row and as an event, and the next stage's session mentions the release in its own comment.

### The helper

`cw ticket snapshot` stays and becomes the only parser. The session fetches the ticket and pipes the document in. On GitHub the helper fetches it itself, because `gh` reports the author's association.

The helper checks the document's shape, the agent marker on each comment, whether the comment is one a session reported posting and, on GitHub, the author's association. For each comment it prints only whether it is the binding pre-flight resolutions, and why. If the state directory is not writable, it still prints that result and leaves the document in the worktree, and cw evaluates and records it after the turn.

It cannot tell that a comment was left out or that text was altered. The courier could not either.

**If a session never calls it,** cw holds no record of the hardening comment, and no comment is treated as binding resolutions. The session may read one as context, or park and ask. Every decision is a row command (`cw dev-queue approve`, `cw dev-queue resolve`, `cw review settle`, `cw review constrain`) and works on every tracker without the helper.

### What replaces the frozen snapshot

Nothing replaces the guarantee that every stage saw the same bytes. A stored snapshot becomes a record of what one session submitted. It is no longer a precondition for launching a stage.

The costs are:

- Two stages can see different versions of a ticket if someone edits it between them. The approved plan is frozen, so IMPL still builds what was approved.
- cw does not act on a new comment. A session reads it as context when it starts; a row-side command is the way to stop or change a lane.
- Off GitHub, PLAN and IMPL can no longer decide before their turn that nothing changed. They run the turn.

The plan gets its own durable copy, because IMPL recovers a lost plan from the outbox today (`src/cw/ticket_snapshot/_plan.py`). When PLAN completes, cw copies `.cw/plan.md` into its state directory with its fingerprint.

### Where provenance is decided

cw code decides it, in `src/cw/ticket_snapshot/`, and only for one thing: which comment is the pre-flight resolutions. The model supplies a document and never the verdict.

A comment is binding hardening resolutions when all of these hold:

- it carries the `<!-- auto-dev-preflight-resolutions -->` marker;
- it is not agent-authored (`is_agent_authored`, self-disclosure phrases included), and no session reported posting it;
- it does not open with a pipeline fixed header and is not a plan of record;
- on GitHub, the author's association, as `gh` reports it, is owner, member or collaborator;
- on other trackers, any commenter qualifies, because access to the ticket is already limited to the workspace.

When several qualify, the newest wins. `operator_ids` is required for nothing. A resolutions section in the ticket body still outranks a comment, but on GitHub only when the issue's author is an owner, member or collaborator. Prohibitions stated in the binding resolutions remain constraints for the fix loop.

No other comment binds anything. A newer comment does not make an approval stale. A session that reads something that worries it may still park and ask.

Sessions post under the operator's tracker account, so each one reports the ids of the comments it posted, and cw records them on the row. A reported id never qualifies as hardening resolutions, marked or not.

### Epic I — One launch policy, no cw restrictions

Every codex stage launches through one builder that inherits the user's configuration. The Claude reviewer and opencode launches stop stripping settings, tools, plugins and environment. The worker guard hooks are deleted, one of them only after the cw bug it hides is fixed. Human gates and the commands that refuse to run inside a dispatch worker are authority checks and are unchanged.

### Epic II — Sessions read and post for themselves

The helper reports trust without needing to record it, cw remembers which comments sessions posted, and the plan gets a durable copy. Each codex stage then reads the ticket itself, writes its long text to files and posts its own comments. A codex review round becomes one session that runs its reviewers as subagents.

### Epic III — Prove it, then delete the courier

The new path runs a real ticket end to end on a non-GitHub tracker before anything is deleted. The courier, the ticket outbox and the per-role review path then go.

### Epic IV — Orchestrator messages to active sessions

`cw session send` already queues a message in a durable per-session mailbox, but only a paused session receives it. An active session gets it through cw's MCP server, when the user's configuration loads that server: the session calls a tool to read and acknowledge its messages at each step boundary. Where the harness also accepts channel pushes, a push tells it to look sooner. Push alone is not enough, because #4031 records that background Claude sessions drop the channel flag. A session without the server gets nothing, and the message stays queued.

## Phasing

| Wave | Track A | Track B |
|------|---------|---------|
| 0 | H2 reported comment ids · S2 other launches | G1 delete guards |
| 1 | S1 codex launch builder · H1 helper trust report · H3 plan copy | G2 idle teammates · P5 commands and recipes · O1 live messages |
| 2 | C1 remove comment authority, then P1 PLAN · P2 IMPL · P4 FINALIZE | P3 REVIEW · R1 report undelivered entries |
| 3 | V1 proof on a non-GitHub tracker | |
| 4 | X3 delete the per-role review path | |
| 5 | X2 delete the ticket outbox | |
| 6 | X1 delete the courier | |

S1 waits for H2, so no codex stage gains tracker tools before cw can record what it posts. Wave 2 stops using the courier without removing it, so any stage can be reverted on its own, and the drain keeps running to empty the queue. Deletion runs from caller to callee: the per-role path calls the outbox, and the outbox calls the courier. None of it starts until V1 is recorded.

## Migration

- **Deleted:** `src/cw/tracker_io/`, the ticket outbox (`src/cw/outbox/`, `outbox_drain.py`, `outbox_producer.py` and their CLI), the courier refresh in `src/cw/ticket_snapshot/_refresh.py`, the worker guards and their settings, and the per-role review path.
- **Kept:** `cw ticket snapshot`, the trust evaluator, the snapshot store, `cw post-comment` as a redacting and marking helper that sessions call, `src/cw/gh/`, the row-side authority commands, and the session mailbox.
- **Stored snapshots** stay on disk and still load. C1 adds an optional author association; a comment without one does not qualify on GitHub. #3738 still owns their garbage collection.
- **Queued outbox entries** are not migrated. The drain keeps emptying the queue until X2. R1 makes `cw doctor` list anything still undelivered, with file paths, so it can be posted or dropped.
- **Old events and rows** still load, including the `outbox.*` event types.
- **Comment decisions** stop working when C1 ships. A decision recorded only in a comment no longer applies; record it with the row command.
- **ADR-0013** stands: ticket work is agent work and cw's only tracker client is GitHub's. Its two tracker-turn updates are withdrawn. **ADR-0023** is superseded by ADR-0029, and its courier keeps running until X1 lands.
- **Earlier RFCs:** this reverses RFC 0018 D-1's tracker turn and the REVIEW half of its D-2. In RFC 0019 it reverses D-B3 and D-B5 to D-B8 (D-B4 becomes moot), D-D1's use of the store as the record of ticket text, and D-D2. RFC 0019 D-B1 (a post is a mirror, never the record) stands; D-D3 (`operator_ids` binding) is reversed by the amendment. RFC 0021 D-A5 now means that the worker posts its question and the orchestrator posts its answer.
- **Open tickets:** #4547 and #4519 describe live defects in the courier: wave 2 removes its callers and X1 the code, so a fix before then is worth making only if the lane is needed sooner. #3715, #3716, #3753 and #3755 become obsolete at X2. #4155, #4159, #4160, #4288 and #4063 become obsolete at G1, as do the guard parts of #4152, #4162, #4175 and #4456. #3743 and #4173 concern ticket text cw injects into codex prompts and become obsolete as wave 2 stops injecting it. #2786 asks cw to fetch and filter comments before the model sees them, which this RFC decides against. #3317, #3318 and #2464 plan work on the per-role review path and need re-scoping against P3. #4015 needs its scope reworded. #2255 narrows to sessions without cw's MCP server. #4441 matters more, because a codex sandbox without network cannot post through `gh`.

## Resolved decisions

- **D-1 — The session reads the ticket.** Every stage session on every harness fetches the ticket with its own tools. cw launches no agent to fetch one.
- **D-2 — The session posts its own work.** Each session posts when it finishes. No session or daemon posts another's text. A failed post never blocks a stage; the outcome says it failed (RFC 0019 D-B1).
- **D-3 — Structured output holds what cw branches on.** Status, enums, ids, digests, paths and one-line summaries. Plans, review write-ups and PR descriptions are files the session writes. Review findings stay structured, because the fix loop and the convergence ledger read them, but they travel in a file.
- **D-4 — cw code decides which comment is the hardening comment.** The evaluator in `src/cw/ticket_snapshot/` decides nothing else. An uncalled evaluator binds nothing.
- **D-5 — A reported comment id never binds.** A comment a session reported posting does not qualify as hardening resolutions, with or without the agent marker.
- **D-6 — A snapshot is a submission, not a precondition.** No stage needs one to launch, and no decision rests on one. Approval lives on the row, so none is held for a missing submission.
- **D-7 — The plan has a durable copy.** cw stores the completed plan and its fingerprint in its state directory. IMPL recovery reads that copy and never a ticket comment.
- **D-8 — GitHub stays special for two things.** Author associations for the hardening comment, and daemon work on pull requests, CI and merges. Sessions post to GitHub tickets the same way they post anywhere else.
- **D-9 — cw opens the pull request, the session describes it.** cw runs `gh pr create` with its required sections before the FINALIZE turn. The session writes the title and description to a file and posts the link. cw applies the text and arms the merge only after the turn succeeds.
- **D-10 — One codex launch builder.** It inherits user configuration and may set only model, reasoning effort, output capture and worktree. `approval_policy=never` follows RFC 0024 D-S1 wherever it is still passed.
- **D-11 — No restriction the user did not configure.** The rule covers launch flags, stripped settings, tool denies, environment allowlists and guard hooks, on every harness. Restrictions the user opted into, such as `disallowed_mcp_tools` and the worker profile, stay.
- **D-12 — Guards are deleted, not made optional.** An opt-in guard still has to be maintained. Where a guard hides a cw defect, the defect is fixed first (G2). Advice the guards enforced stays in the stage prompts and `CLAUDE.md`. Checks `cw doctor` runs afterwards stay.
- **D-13 — The read-only check stays.** It runs after a review or plan turn and asks whether the result still describes the reviewed commit. It denies the harness nothing. It must accept the files and posts this RFC asks sessions to make.
- **D-14 — One review session per round.** A codex review round is one turn that runs its reviewers as subagents, writes the findings file and posts its verdict. cw still checks that every required reviewer reported, applies the ledger and routes. The confirm round has the same shape on either harness.
- **D-15 — Commands print, callers post.** `approve`, `resolve` and `settle` write the row and return comment text. The calling session posts it, marked as agent-authored. The row is the authority.
- **D-16 — The outbox is for the orchestrator and active sessions only.** It reuses the session mailbox (ADR-0017). Live delivery needs cw's MCP server loaded through the user's MCP or plugin configuration. The session reads messages with a tool, and a channel push is an extra where it works. There is no fallback for other harnesses, and cw does not add the server to a worker itself.
- **D-17 — Proof before deletion, callers before callees.** V1's record on a real non-GitHub ticket gates every deletion of courier, outbox and per-role review code.

- **D-18 — A session that cannot read its ticket stops.** It reports the existing missing-context reason, naming the tool that failed, and does not work from memory or from a stored snapshot.
- **D-19 — The row is the only place a decision binds.** Approvals, resolutions, settlements, voids and constraints bind through row commands only. The comment approval token, plan approval state read from the ticket, dispositions read back from comments, the stale-approval check and the destructive-directive park are removed.
- **D-20 — Hardening resolutions are the one binding comment.** The author rules are under *Where provenance is decided*.
- **D-21 — Long prose belongs on the ticket.** Plans, hardening answers and review findings are read there. The row holds status, fingerprints, approvals and settlements. cw keeps the H3 plan copy, which IMPL checks against the fingerprint approved on the row.

### Rejected approaches

- **Harden the courier** with stronger checks on its output. A model stays the only witness, so more checks add cost and no trust.
- **Give cw a client for other trackers.** ADR-0013 rejected it. It means credentials, schemas and rate limits for every tracker, for work the harness already does.
- **Drop the codex lane off GitHub.** Unneeded once the lane keeps its MCP servers.
- **Have the next stage's agent post queued comments.** It still makes one session carry another's words, and a parked ticket has no next stage.
- **Keep one cw posting turn.** That is the courier with a smaller job.
- **Let the FINALIZE session open the pull request.** It would need network inside a codex sandbox, which some hosts deny, where cw's own `gh` call works today.
- **Recover the plan from the ticket comment.** That makes a mirror into a source of truth.
- **Require the helper call before every stage may complete.** It makes a trust report into a gate and blocks lanes over a comment nobody needed.
- **Let each session format its own park comment.** `cw dev-queue resolve` answers questions by number, so cw renders that text and the session posts it unchanged.
- **Make the guards opt-in.** See D-12.
- **Interrupt a live session to deliver a message** by stopping and respawning it. It can lose work in progress, which is why #2255 was deferred.

## Tickets

### S1 — One codex launch builder that inherits user configuration

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** H2
- **Context:** PLAN, IMPL and FINALIZE disable the user's MCP servers at launch while REVIEW inherits them, so one harness has two launch policies and three stages cannot reach the ticket. The courier's own argv is left alone until X1.
- **Scope:** D-10, D-11
- **Acceptance:**
  - PLAN (including its text and review turns), IMPL, FINALIZE, REVIEW and the fix turn build their argv through one shared function.
  - With default settings, none of those argvs contains an MCP server override, an `enabled_tools` override, an app disable, `--ignore-user-config` or `--sandbox`.
  - A model or reasoning-effort pin appears only when the lane sets one.
  - Until wave 2 moves a stage, its prompt still tells the session that cw posts for it, so nothing is posted twice.
  - One parametrized test covers every codex launch site except `tracker_io` and fails when a new site bypasses the builder.
  - `PLAN_TRACKER_READ_TOOLS` and its callers are removed, and `ToolNarrowing` is consulted only by `tracker_io`.
  - `config/CONFIG_REFERENCE.md` and `ARCHITECTURE.md` describe one launch policy, and all repo quality gates pass with coverage floors unchanged.

### S2 — Claude reviewer, worker and opencode launches stop restricting the harness

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** The Claude reviewer launch strips settings, MCP servers, tools and slash commands, worker spawns carry a cw-chosen `EnterWorktree` deny, and opencode runs with `--pure` and an environment allowlist. The user configured none of these.
- **Scope:** D-11
- **Acceptance:**
  - The Claude reviewer argv no longer contains `--tools`, `--permission-mode`, `--setting-sources`, `--strict-mcp-config` or `--disable-slash-commands`.
  - A DAEMON worker spawn passes `--disallowed-tools` only when the operator set `disallowed_mcp_tools`, with exactly those patterns.
  - The stage preamble tells a worker it is already in its own worktree and must not call `EnterWorktree`, replacing the deny from #3957, and no stage doc tells it to (#4002).
  - The opencode argv has no `--pure`, and its environment is the parent environment plus cw's scratch-directory variables.
  - The reviewer therefore runs hooks from the user's and the checked-out branch's settings, as other cw workers do; the docs say so.
  - The opt-in worker profile behaves as before.
  - Tests assert each argv and environment with settings omitted and with settings supplied, and all repo quality gates pass with coverage floors unchanged.

### G1 — Delete the worker guard hooks

- **Epic:** I
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** cw installs PreToolUse hooks that refuse Bash commands, background tools and subagent shapes by pattern. They miss some forms and refuse some normal work, and each harness already has its own permission system.
- **Scope:** D-11, D-12, D-13
- **Acceptance:**
  - `guard-cwd`, `guard-busy-wait`, `guard-git-stash`, `guard-host-kill`, `guard-hook-install` and `background-tool-guard-pre` are removed, with their modules, `_shell_scan.py` and their tests.
  - `cw agent-spawn-pre` keeps the subagent counter that the Stop hook reads, stops refusing forked and untyped spawns, and keeps only the named-spawn refusal (#2688) until G2 removes it.
  - The stage docs advise against forks and untyped spawns, and `cli/_hook_io.py` no longer imports from the deleted scanner.
  - New worker settings contain no other refusing hook. The removed command names still resolve to a hidden command that exits 0, because an unknown command exits 2 and a worker started before the upgrade would have every Bash call blocked; a test runs the old settings against the new CLI.
  - The guard settings are removed from the orchestrator, lane and context models; a config that still sets one fails to load with a message naming the key and the removal, as RFC 0024 D-S2 did.
  - `refuse_inside_dispatch_worker`, the human gates and the read-only check are unchanged, and the `cw doctor` hook-install checks remain.
  - `CLAUDE.md`, `config/CONFIG_REFERENCE.md` and the stage docs keep the advice about shared stashes and host-wide kills without claiming enforcement, and ARCHITECTURE.md principle 17 and anti-pattern 17 lose the sentence that allows extending an existing guard.
  - All repo quality gates pass with coverage floors unchanged.

### G2 — Finish a session whose only remaining work is an idle teammate

- **Epic:** I
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** G1
- **Context:** A named subagent goes idle instead of returning, the Stop hook keeps counting it, and the session never completes, which blocks the ticket's next stage. cw refuses named spawns to avoid this. #2710 holds the capture steps for the real fix.
- **Scope:** D-11, D-12
- **Acceptance:**
  - The background-task entry for an idle teammate is captured from a real worker before the rule is written, as #2710 requires.
  - Once a stage result is routed and only idle teammates remain, the session completes and its worker stops within one Stop cycle, and the next stage is claimed without operator action.
  - A session with a working subagent is never completed by this rule.
  - The named-spawn refusal and `subagent_spawn_guard_enabled` are then removed, and a config that still sets the key fails to load with a message naming it.
  - ADR-0014 is respected, #2710 is closed by this change, and all repo quality gates pass with coverage floors unchanged.

### H2 — Comments a session reports posting never grant authority

- **Epic:** II
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Sessions post under the operator's tracker account, so an agent comment with a missing marker would read as operator text. The courier appended the marker itself on codex lanes, and that protection goes away with it.
- **Scope:** D-2, D-4, D-5
- **Acceptance:**
  - The stage result accepts an optional list of posted comment ids and an optional post-failure reason; results without them validate as before.
  - Ids are stored on the queue row when the result is recorded, accumulate across stages and survive a requeue.
  - The evaluator separates what grants from what restrains, where one operator-text purpose serves both today (`src/cw/codex_plan/_tracker.py`); without listed ids, every existing result is unchanged.
  - A listed id is treated as agent-marked for plan approvals, resolutions, settlement sources, void and settlement blocks and any other grant, on each tracker where the marker denies that grant today.
  - A listed id with no marker still counts as an operator constraint and still makes an earlier approval stale, shown by a test in which a session claims the operator's objection and the approval does not stand.
  - Where today's rules bind a marked comment (GitHub void and settlement blocks, the plan of record), a listed id binds as before.
  - Claiming a comment that has no marker records one event naming the session and the comment.
  - The session reports the id its tracker tool returned; `cw post-comment` prints ids on the tracker where it posts itself.
  - The shared stage preamble tells every harness, opencode included, to end each comment with the marker and to report its id.
  - All repo quality gates pass with coverage floors unchanged.

### H1 — The ticket helper reports trust for every comment

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** none
- **Context:** `cw ticket snapshot` records a document and prints a digest and a comment count, so a session cannot see which comments bind, and the command fails where the state directory is read-only.
- **Scope:** D-4, D-6, D-8
- **Acceptance:**
  - `--json` output lists every comment id with a binding result for each purpose the evaluator knows and a reason from a closed set, computed by `bound_comments` and not by a second implementation; the binding rules do not change.
  - When the state directory cannot be written, the command exits 0, prints the same trust result, sets `recorded` to false and leaves the document under `.cw/`; cw evaluates and records that document itself after the turn, ignoring any trust result stored beside it.
  - An invalid document still exits non-zero.
  - The claude-native plan, impl and review docs take what binds from the helper's result on every tracker and no longer apply the provenance rules in prose.
  - An author conflict is reported per comment, and that comment does not bind.
  - On GitHub the helper still fetches for itself and refuses `--from-json`.
  - The help text and `docs/headless-contract.md` state that omissions, altered text and misreported author ids are not detected.
  - The codex PLAN addendum uses this result, so a comment that does not bind cannot close a park item off GitHub (#4367).
  - Existing stored snapshots still load, and all repo quality gates pass with coverage floors unchanged.

### H3 — A durable copy of the approved plan

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** none
- **Context:** When `.cw/plan.md` is missing, codex IMPL recovers the plan from the outbox entry or a ticket comment. The outbox is being removed, and a ticket comment is a mirror.
- **Scope:** D-7
- **Acceptance:**
  - When a PLAN result completes on any harness, cw writes the plan and its fingerprint to its state directory, keyed by client and ticket, before the row advances.
  - IMPL restores a missing `.cw/plan.md` from that copy only when its fingerprint matches the one approved on the row.
  - For rows planned before the upgrade, the existing recovery order still applies when no copy exists; X2 removes that fallback.
  - A missing or mismatched copy blocks with the existing missing-plan reason, naming which check failed.
  - All repo quality gates pass with coverage floors unchanged.

### C1 — Remove comment authority

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** H1, H2, P5
- **Context:** A comment can still approve a plan, answer a park, settle or void a finding, constrain a lane and stale an approval. Tracked as #4646.
- **Scope:** D-4, D-5, D-8, D-19, D-20, D-21
- **Acceptance:**
  - No code path or stage doc grants an approval, a resolution of a parked row, a settlement, void or constraint from a ticket comment, or treats a newer comment as staling an approval. The one binding comment is the pre-flight resolutions, and the docs say so in one place.
  - Prohibitions in the binding resolutions still reach the fix loop as constraints, and `select_constraint_comment` follows the new author rules.
  - A resolutions section in the body of a GitHub issue opened by an untrusted author does not bind.
  - Plan recovery no longer reads a ticket comment. The outbox step stays until X2; a row with neither copy blocks for a missing plan.
  - The hardening comment binds under the author rules above, tested for a trusted author, an untrusted GitHub author, an agent-marked comment and a reported id.
  - A fresh row for a hardened ticket receives its pre-flight resolutions; a fresh row for a ticket with old approval comments starts unapproved.
  - `operator_ids` still loads and is documented as unused.
  - `destructive_directive_requires_operator` leaves the vocabulary and the stage docs, and ADR-0020 says so.
  - `/harden-ticket` no longer answers a parked row with a marker comment; `cw dev-queue resolve` does.
  - The upgrade note says approving by comment no longer works, names `cw dev-queue approve`, and says that decisions recorded only in comments no longer apply.
  - All repo quality gates pass with coverage floors unchanged.

### P1 — Codex PLAN reads the ticket, writes the plan and posts it

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** S1, H1, H2, H3, C1
- **Context:** Codex PLAN returns the whole plan as a JSON string, and cw writes it to disk and queues it as a comment. The approval gate needs the plan readable on the ticket before a human decides.
- **Scope:** D-1, D-2, D-3, D-6, D-13
- **Acceptance:**
  - The plan and revise turns write `.cw/plan-draft.md` themselves; `plan_markdown` is gone from every PLAN output schema.
  - cw still owns the leading bookkeeping block, the sign-off markers, the fingerprint and `.cw/plan.md`, and a sign-off marker written by a session is discarded.
  - The prompt tells the session to read the ticket with its own tools and pass it to the helper; no PLAN step launches a courier or requires a stored snapshot.
  - No PLAN path completes on a stored snapshot alone, and approval comes only from the row.
  - A session that cannot read the ticket stops with the existing missing-context reason, naming the tool.
  - Each session posts its own work: the plan or revision it wrote, the questions it parks on, or the blocking findings it raised.
  - cw renders the park comment, with its existing header, numbering and agent marker, from the questions the session wrote to a file, and the session posts that text unchanged.
  - Tests show that the posted park questions match what `cw dev-queue resolve` answers by number.
  - The approval binds to the draft's fingerprint on the row, as today, and each posted plan shows its fingerprint so a human can compare them.
  - If the plan post failed, the attention event for `plan_pending_approval` says the plan is not on the ticket and gives the draft's path.
  - The read-only check accepts the draft file and still refuses a changed tracked file or a moved HEAD.
  - A failed post appears in the outcome and does not change the stage's status.
  - Hermetic tests cover complete, parked, revised and post-failed runs, and all repo quality gates pass with coverage floors unchanged.

### P2 — Codex IMPL reads the ticket itself

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** S1, H1, H2, H3, P5, C1
- **Context:** Codex IMPL refreshes a snapshot through the courier before its turn, blocks when there is none, and off GitHub can advance without a turn because a stored snapshot looks unchanged.
- **Scope:** D-1, D-2, D-6, D-7
- **Acceptance:**
  - IMPL launches with no stored snapshot present and never launches a courier.
  - The prompt tells the session to read the ticket and its comments before editing and to pass them to the helper.
  - A session that cannot read the ticket stops with the existing missing-context reason, naming the tool.
  - Off GitHub, no path advances IMPL without a turn on the strength of a stored snapshot; the GitHub path is unchanged.
  - Operator constraints from the row reach the prompt as today.
  - The session posts its own completion or blocked comment, and includes any gate-recipe release recorded on the row since the last stage.
  - All repo quality gates pass with coverage floors unchanged.

### P3 — One codex review session per round

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** S1, H1, H2, C1
- **Context:** A built-in codex review round launches one turn per role, and cw merges the documents, renders a comment and queues it. RFC 0025 A1 showed that one codex turn can follow a review skill and use subagents.
- **Scope:** D-1, D-2, D-3, D-13, D-14
- **Acceptance:**
  - A built-in review round is one turn that reads the ticket, runs the resolved roster as subagents, writes one findings file under `.cw/` and posts its verdict.
  - cw validates the file against the existing findings models and blocks, naming the reviewer, when a required role is missing or failed.
  - Severity rules, the convergence ledger, dispositions, the fix loop and routing give the same outcome as today for the same findings, shown by tests that feed one findings set through both paths.
  - Voided findings, settlements and constraints come from the row, plus the prohibitions in the hardening resolutions.
  - The confirm round runs as one session on codex or Claude with the same file contract.
  - No review, `cw review confirm` or `delta-confirm` round launches a courier or requires a stored snapshot, and a reviewer that cannot read the ticket stops with a typed reason.
  - A round with a failed reviewer and a MUST_FIX finding is a partial round and is never replayed as a finished one (#4153).
  - A failed round keeps its event stream (#4548).
  - cw renders no review comment for posting; the worktree copy of the verdict remains.
  - A lane setting selects the per-role path until X3 removes it, and all repo quality gates pass with coverage floors unchanged.

### P4 — Codex FINALIZE describes the pull request and posts the link

- **Epic:** II
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** S1, H1, H2, P5, C1
- **Context:** FINALIZE returns `pr_title`, `pr_body` and `override_section` as JSON strings, cw creates the pull request after the turn, and cw queues the link as a ticket comment.
- **Scope:** D-1, D-2, D-3, D-6, D-8, D-9
- **Acceptance:**
  - On the create path, every existing pre-create gate runs first, then cw opens the pull request with its required sections, then the turn runs with the URL in its prompt.
  - The session writes the title, description and any override section to a file, and cw applies them in its existing single body write.
  - The merge is armed only after the turn succeeded and the body was applied; a failed turn leaves an unarmed pull request that a requeue reuses.
  - A turn that reports a blocker, or writes an empty title or description, parks the row; its text is never applied to the pull request and the merge is never armed (#4512).
  - The session's comment includes any gate-recipe release recorded since the last stage.
  - The session posts the link, and a requeue whose row already records a posted link does not ask for a second one.
  - The merge gate, quality gates, override refusal, fence and `pr.auto_merge` handling are unchanged.
  - FINALIZE launches no courier, and all repo quality gates pass with coverage floors unchanged.

### P5 — Orchestrator commands and gate recipes stop posting

- **Epic:** II
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** H2
- **Context:** `approve --post-marker`, `resolve --post`, the review settle command and two gate recipes queue ticket comments. The row already records each decision, so the comment is a mirror. A settlement block is also read back from the ticket, where it repeats what the row holds.
- **Scope:** D-2, D-8, D-15
- **Acceptance:**
  - The three commands write the row as before, print the comment text for the caller to post, and make no tracker call.
  - `--post-marker` and `--post` are removed; using one fails with a message that names the new behaviour.
  - The printed text ends with the agent marker, and posting or not posting it never changes a decision the row holds.
  - A gate recipe records its release and predicate values on the row and in its event, and the next stage's context carries them; the claude-native stage docs mention the release in that stage's comment.
  - `.claude/commands/auto-dev.md`, `src/cw/data/contract_manifest.yaml` and the cw-orchestration, cw-followup and harden-ticket docs tell the orchestrator session to post with its own tools, and all repo quality gates pass with coverage floors unchanged.

### O1 — An active session reads its queued messages through cw's MCP server

- **Epic:** IV
- **Wave:** 1
- **Sprint:** 2
- **Depends on:** none
- **Context:** `cw session send` stores a message durably, but only a paused session receives it, by respawn. cw ships an MCP server with session tools and a push channel, and background Claude sessions drop the flag that enables the push (#4031).
- **Scope:** D-16
- **Acceptance:**
  - An MCP tool returns the unread messages for the calling session and another acknowledges them; the mailbox cursor advances only on acknowledgment, and a redelivered message keeps its id.
  - A session can read only its own mailbox.
  - Where the harness accepts channel pushes, queuing a message pushes one notice to that session only; the push is never counted as delivery.
  - The shared stage preamble tells a worker to check for messages between steps when the tool is available and to carry on when it is not.
  - Without the server, the command still exits 0 and reports the message as queued and undelivered, with the reason.
  - cw adds no channel flag or MCP server to a worker launch, and delivery never stops, respawns or interrupts a session; the paused-session path of ADR-0017 is unchanged.
  - A message grants no authority: approvals, resolutions and settlements still go through their row-side commands.
  - One recorded live run shows a background worker reading a message while active, ADR-0017 gains a dated update, and all repo quality gates pass with coverage floors unchanged.

### R1 — Doctor lists undelivered ticket comments

- **Epic:** III
- **Wave:** 2
- **Sprint:** 3
- **Depends on:** none
- **Context:** Entries queued before a stage moves may never be delivered, for example when a connector needs re-authentication, and X2 deletes the code that would retry them.
- **Scope:** D-2, D-17
- **Acceptance:**
  - `cw doctor` lists each undelivered outbox entry with its client, ticket, age and file path, and says that a later release removes the outbox.
  - It reports nothing when none are undelivered, and an unreadable entry is listed as unreadable.
  - The check is read-only, and all repo quality gates pass with coverage floors unchanged.

### V1 — Prove the path on a non-GitHub tracker

- **Epic:** III
- **Wave:** 3
- **Sprint:** 4
- **Depends on:** P1, P2, P3, P4, P5, R1
- **Context:** Hermetic tests cannot show that a codex session reaches a real MCP tracker. This run happens on the operator's work machine, and it gates every deletion.
- **Scope:** D-1, D-2, D-5, D-17
- **Acceptance:**
  - A real ticket on a non-GitHub tracker goes from PLAN through FINALIZE on an all-codex lane with the user's own MCP configuration.
  - No courier turn and no outbox entry is created during the run, confirmed from cw's events and usage records.
  - The ticket shows the plan, the review verdict and the pull request link, each posted by the session that produced it and ending with the agent marker.
  - A hardened ticket's resolutions reach PLAN, a session-posted comment carrying the same marker does not bind, and the plan is approved with `cw dev-queue approve`.
  - One failed post is exercised, and the stage still completes and reports it.
  - The record posted here holds only outcomes and cw versions, with no ticket ids, client names, tracker URLs or local paths.
  - A defect found in the run is fixed and the run repeated before this ticket closes.

### X3 — Delete the per-role codex review path

- **Epic:** III
- **Wave:** 4
- **Sprint:** 5
- **Depends on:** V1
- **Context:** P3 leaves the per-role path behind a lane setting. RFC 0025 A2 (#4333) deletes the manifest path that shares its code, so whichever lands second rebases on the other.
- **Scope:** D-14, D-17
- **Acceptance:**
  - The role launcher, sharding, per-role persistence, inlined-prompt builder and Claude per-role runner are deleted, with the lane setting that selected them.
  - The findings models, ledger, fix loop and routing are untouched except for imports.
  - Real rounds with at least one blocking finding, one fix cycle and one confirm are on record from V1 or a later lane before this merges.
  - A config that still sets the removed lane setting fails to load with a message naming it, and all repo quality gates pass with coverage floors unchanged.

### X2 — Delete the ticket outbox

- **Epic:** III
- **Wave:** 5
- **Sprint:** 5
- **Depends on:** X3, H3, P5, R1
- **Context:** After wave 2 nothing enqueues a ticket comment. The doctor's separate audit outbox for routed results has only the name in common and stays.
- **Scope:** D-2, D-7, D-16, D-17
- **Acceptance:**
  - A release containing R1 has already shipped when this merges.
  - A failed post caused by an expired connector reaches the operator through the stage's post-failure reason, replacing the outbox's own notice.
  - `src/cw/outbox/`, `outbox_drain.py`, `outbox_producer.py`, `outbox_prose_plan.py`, `outbox_needs_you.py`, `codex_stage_post.py`, the dispatch drain, the `cw outbox` commands and the client `outbox` setting are deleted; `UnreachableCause`, which the courier still imports until X1, moves into `src/cw/tracker_io/` first.
  - A `clients.yaml` that still sets `outbox` fails to load with a message naming the key.
  - H3's fallback to outbox entries and ticket comments is removed.
  - Event logs that contain `outbox.*` events still load, and the operator channel no longer lists them as pushed events.
  - Files already in the state directory are left in place, and the release notes say they can be removed.
  - All repo quality gates pass with coverage floors unchanged.

### X1 — Delete the courier

- **Epic:** III
- **Wave:** 6
- **Sprint:** 5
- **Depends on:** X2
- **Context:** After X2 nothing calls the tracker turn. This removes the code, its configuration and its tests.
- **Scope:** D-1, D-6, D-17
- **Acceptance:**
  - `src/cw/tracker_io/`, the courier branch of `src/cw/ticket_snapshot/_refresh.py`, `ToolNarrowing`, the courier's read-only role and their tests are deleted, and helpers other modules import from there are moved first.
  - `cw codex` launch-site inventories and usage records no longer list a tracker turn, while old usage records still load.
  - A test fails if any module under `src/cw/` launches an agent in order to read or write a ticket.
  - Doctor checks, `ARCHITECTURE.md`, `docs/headless-contract.md`, `docs/dispatch-runbook.md` and `config/CONFIG_REFERENCE.md` no longer describe a courier.
  - #4547 is closed as obsolete with a link to this change, and all repo quality gates pass with coverage floors unchanged.

## References

- `src/cw/cli/ticket.py:95` — the helper: stdin document off GitHub, cw's own fetch on GitHub.
- `src/cw/ticket_snapshot/_binding.py:186` — `bound_comments`, the only trust evaluator.
- `src/cw/ticket_snapshot/_refresh.py:238` — `snapshot_for_stage`, the refresh that launches the courier off GitHub.
- `src/cw/ticket_snapshot/_plan.py:115` — plan recovery from the outbox, then from a ticket comment.
- `src/cw/tracker_io/_argv.py:121` — `_disable_others`, which PLAN, IMPL and FINALIZE reuse to switch off the user's MCP servers.
- `src/cw/codex_review/_roles.py:156` — the codex argv that inherits user configuration, the base for S1.
- `src/cw/codex_review/_engine_turn.py:1` — the one-turn review round to generalize in P3.
- `src/cw/claude_review/_runner.py:53` — the stripped Claude reviewer launch.
- `src/cw/spawn.py:105` — cw's own `EnterWorktree` deny.
- `src/cw/opencode_runner.py:195` — opencode's `--pure` launch, with its environment allowlist in `build_env` below it.
- `src/cw/spawn_hooks.py:125` — the hook settings that install the guards.
- `src/cw/codex_plan/_result.py:126` — `plan_markdown` in the PLAN output document.
- `src/cw/stage_verification/finalize_result.py:123` — the FINALIZE output document.
- `src/cw/outbox_producer.py:97` — `enqueue_prose`, called from six places.
- `src/cw/reconcile/gate_recipe_comments.py:189` — the one enqueue with no agent present.
- `src/cw/session_inbox.py:191` — the session mailbox, read only by the resume trigger today.
- `src/cw/_events_channel_base.py:722` — the MCP channel capability O1 builds on.
- `ARCHITECTURE.md:468` — principle 17, "Trust the harness".

## Issues

Issues: [milestone 33](https://github.com/mattwwarren/claude-workspace/milestone/33), epics #4590 (I), #4591 (II), #4592 (III) and #4593 (IV).

- **Sprint 1:** #4598 (H2), #4594 (S1), #4595 (S2), #4596 (G1)
- **Sprint 2:** #4599 (H1), #4600 (H3), #4597 (G2), #4605 (P5), #4606 (O1)
- **Sprint 3:** #4646 (C1), then #4601 (P1), #4602 (P2), #4603 (P3), #4604 (P4); #4607 (R1)
- **Sprint 4:** #4608 (V1)
- **Sprint 5:** #4609 (X3), #4610 (X2), #4611 (X1)

Pulled in: #2710, #4002, #4367, #4512, #4547 and #4548.
