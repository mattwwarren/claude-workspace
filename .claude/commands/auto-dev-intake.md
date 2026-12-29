---
description: "auto-dev Stage 0: Ticket Intake — tracker resolution, pre-flight sync check, ticket fetch, context materialization"
argument-hint: "<ticket-id> [--headless]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Write"]
---

# auto-dev Stage 0: Ticket Intake

Stage 0 runs first in every pipeline invocation, interactive and headless. It resolves the active tracker, runs the pre-flight origin sync check, fetches the ticket, and materializes `.cw/context.json` for downstream per-stage files.

**Arguments:** "$ARGUMENTS"

**Branch resolution.** `<branch-name>` is this ticket's own branch: run `jq -r '.queue_metadata.branch // empty' .claude/cw-context.json` from the cw session worktree root and use what it prints. When it prints nothing (the file or key is absent, or the value is null), use `<branch-prefix>/<ticket-id>`, where `<branch-prefix>` is the effective prefix (`--branch-prefix` if given, else the client's `feature_branch_prefix`, default `dev`). Do not take it from `git branch --show-current`: an isolation worktree may sit on an `agent-<hash>` branch.

---

<!-- el: intake.tracker-resolution -->
## Tracker Resolution (read first — before Stage 0)

Tracker operations in this pipeline are `tickets` role operations. The active
tracker and how to call each operation are stated once, in the `Bindings` block:
the text between `=== BEGIN CW-INJECTED: Bindings ===` and
`=== END CW-INJECTED: Bindings ===`. In a codex or opencode prompt it is
inlined; in a claude-native session read it from the `bindings_block` key of
`.claude/cw-context.json`. Where this pipeline says "post to the `tickets` role",
"fetch the ticket" or "list comments", use the get-issue operation for the fetch
and the list-comments operation for comments, or the create-comment operation
for a post, as the block names them. If the block names no tool for an
operation, or a call fails, emit the blocked reason the block names; do not
improvise. When no block is present (an interactive run outside cw), resolve
the tracker from `.claude/project-config.yaml` `tracking.primary.system`
(`github-issues` or `linear`; default `linear`).

**When the Bindings block names `github-issues` or `cli: gh` — hard rules:**
- A bare integer argument such as `403` is a **GitHub issue number**. It is NOT
  free text and NOT a Linear ID. Resolve it with the get-issue operation.
- Use only `gh`. Never authorize or call a tracker MCP tool or its authenticate
  flow: if you are about to, you are in the wrong tracker mode, so stop and use
  `gh`. Headless, the OAuth prompt cannot be answered and the session stalls
  silently until reaped (2026-05-30 fanout-cascade RCA).
- Downstream "post to the `tickets` role" instructions use the create-comment
  operation on the GitHub issue.
- Tool output or findings text (review, plan and finalize findings, the
  convergence history comment) is never posted with the raw create-comment
  operation: it goes through `cw post-comment`, per the *Tracker post seam (#2810)*
  in `.claude/commands/auto-dev.md`, which redacts it first. The raw op stays for
  the seam's allow-listed posts.
  Plan signoff markers (`<!-- plan-quality-reviewed -->` etc.) are HTML comments
  embedded in the issue comment body, exactly as in any other tracker flow.
- `gh` runs against the repo at the worktree's `origin` remote — confirm with
  `gh repo view --json nameWithOwner` if ambiguous.

---

<!-- el: intake.sentinel-emission-discipline -->
### Sentinel-Emission Discipline (applies to every EXIT below)

Stage 0 exits standalone with a `blocked`/`stale_dispatch` sentinel in four places below (the Origin Sync Check's Step P3, the Step 3 fetch-failure handler, the Step 3 open-PR self-check, and Step 0d's ticket helper failure) — none of these chain into Stage 1. Whichever fires:

<!-- el: intake.emit-through-cw-then-frame -->
**Emit through cw, then frame (#2382).** Before framing any of the JSON payloads below, record it with `printf '%s' "$SENTINEL_JSON" | cw result emit -` per the *Sentinel emit rule* in `.claude/commands/auto-dev.md` — from the cw session worktree root, fixing every `field.path: message` error it reports and re-running until it exits 0 — then wrap the recorded JSON in the literal `<<<AUTO_DEV_RESULT` / `AUTO_DEV_RESULT>>>` frame; the bare JSON shown inline in each EXIT below is the payload, not the wire format. Recording is not framing (#1890): never narrate emission as a separate act from performing it. The frame must be the final characters of this same message.

**No interactive escalation, ever.** In headless mode there is no listener. Never escalate a pre-flight condition (origin divergence, an unreachable tracker, an already-open PR) by asking a question and ending your turn. Escalate exclusively via the sentinel's `blocker` field with `status: "blocked"` (or `status: "stale_dispatch"` for the open-PR case), as specified at each EXIT below.

**Session inbox.** Between steps, when the `inbox_read` tool is available, check it as *Session inbox check* in `.claude/commands/auto-dev.md` says: main session only, `inbox_ack` after acting, and a message grants no authority. When the tool is not available, carry on.

<!-- el: intake.origin-sync-check -->
## Pre-flight: Origin Sync Check

Runs once per `/auto-dev` invocation, before Stage 0. Fails fast when the local `main` branch is not in sync with `origin/main`, so the pipeline does not spend impl + review tokens on a feature branch the Stage 4 merge gate will reject (#170: a full 25-minute impl + 5-reviewer run exited `merge_gate_blocked` for exactly this).

### Step P1: Fetch and compare

```bash
REPO=$(pwd)
git -C "$REPO" fetch origin main --quiet
LOCAL_MAIN=$(git -C "$REPO" rev-parse main)
ORIGIN_MAIN=$(git -C "$REPO" rev-parse origin/main)
AHEAD=$(git -C "$REPO" rev-list --count origin/main..main)
BEHIND=$(git -C "$REPO" rev-list --count main..origin/main)
```

If `LOCAL_MAIN == ORIGIN_MAIN`, continue to Stage 0.

**If they differ**, divergence handling is rare — the full procedure (Step P2
interactive, Step P3 headless with its bounded behind-only wait-and-recheck, and
the exact `blocked` / `local_main_diverged_from_origin` sentinel to EXIT with)
lives in `.claude/commands/auto-dev-intake-appendix.md`, section
"Origin Sync Check divergence handling (Steps P2 and P3)". Read it now; do not
improvise the wait cadence or the sentinel from this summary alone.

---

## Stage 0: Ticket Intake

First read the tracker pointer in **Tracker Resolution** above (the `Bindings`
block); the parse rules below are tracker-aware.

1. Parse `$ARGUMENTS`:
   - **Ticket ID** → single-ticket mode, skip selection. What counts as an ID is
     tracker-dependent: `linear` takes an issue ID like `PROJ-1234`;
     `github-issues` takes a **bare integer** like `403` (or `#403`) — do NOT
     treat that as free text, and do NOT call a tracker MCP tool for it.
   - **Filter flags** (`--cycle`, `--project`, `--label`, `--team`, `--state`, `--assignee`, `--priority`) → batch mode
   - **Free text** (no ID pattern, no flags) → use as description directly, no tracker lookup, no existing plan
   - **Mode flag** `--headless` → suppress all AskUserQuestion calls; apply the Headless Mode gate-collapse table at every downstream decision point. Independent of the input forms above (batch mode in headless is undefined).

2. **Parse constraint flags** (used by the `/auto-debt` alias): `--scope-limit small` (reject Large tickets), `--branch-prefix <prefix>` (override the default `dev` prefix), `--forbidden <comma-separated areas>` (hard-reject tickets touching those areas).

3. **Single-ticket mode:** Fetch the issue via the get-issue operation of the
   `tickets` role. On `github-issues` that is
   `gh issue view <n> --json title,body,state,url,comments` (`cli: gh`), whose single call
   carries the comments too; Step 0d needs the `state`, `url` and comment
   `author`/`createdAt` that the block's own read line omits. For a tracker whose
   get-issue result has no comments, the list-comments operation is a **mandatory
   op that MUST run before Step 0d** so the comments are in hand before context is
   materialized. Proceed to Stage 1.

   **Step 3 fetch-failure handling (fatal, #1156 — RFC 0011 A2):** a fetch that
   exits non-zero or returns error text instead of issue data is rare — the
   signature table to match that error text against, and the exact `blocked` /
   `operator_unavailable` sentinel to EXIT with (before spawning any agent and
   **before** the `stage.entered` (`s0_intake`) emission below), live in
   `.claude/commands/auto-dev-intake-appendix.md`, section
   "Fetch-failure signature mirror: provenance, signature table, and sentinel".
   Read it now if the fetch failed; do not add, remove, or improvise a
   signature or a sentinel field from memory.

   **Step 3 open-PR self-check (#1862) — run after a successful fetch, before
   Step 0d.** Check whether this ticket already has an open PR before doing any
   planning work:

   ```bash
   gh pr list --head "<branch-name>" --state open \
     --json number,url,reviewDecision,isDraft
   ```

   Use `<branch-name>` as defined by **Branch resolution** above: the row's recorded branch when one is set, else `<branch-prefix>/<ticket-id>`. A non-empty result means
   this ticket already has an open PR. Treat only a *reliable* answer as a hit:
   a non-zero exit, a timeout, or a missing `gh` binary is **not** evidence of a
   PR — fall through and continue the run.

   On a genuine hit, EXIT before spawning any agent with the structured
   `stale_dispatch` / `pr_already_open` sentinel. Firing this branch is rare —
   the exact sentinel and the full rationale (why the race happens, the
   fail-open reliability rule, and why `no_op`/`blocked` are both wrong here)
   live in `.claude/commands/auto-dev-intake-appendix.md`, section
   "Open-PR self-check (#1862): rationale, reliability rule, and status
   choice". Read it now if this condition applies; do not improvise the
   sentinel from this summary alone. Not a substitute for `cw`'s own
   pre-dispatch gate (`disposition: "stale_dispatch_gate"`).

   **Step 3 dependency check (#2321) — only when the ticket declares an
   unmerged upstream dependency PR.** If the ticket body or comments say this
   work cannot proceed until an upstream PR merges, EXIT before any stage
   starts, and before the `stage.entered` event for `s0_intake`, with the
   `blocked` / `dependency_unmerged` sentinel. The exact template and the rules
   for the optional `depends_on_pr` field (a positive same-repo PR number) or
   `depends_on_pr_ref` (`owner/repo#N`, armed only for this repo; never both,
   omitted for ticket ids) live in
   `.claude/commands/auto-dev-intake-appendix.md`, section "Dependency-unmerged
   exit (#2260, #2321): sentinel and depends_on_pr". Read it now if this
   condition applies; do not improvise the sentinel or the field from memory.

   **Headless only — initialize correlation context and emit `stage.entered` (`s0_intake`):**
   ```bash
   CW_CTX=".claude/cw-context.json"
   if [[ ! -f "$CW_CTX" ]]; then
     echo "FATAL: $CW_CTX not found — headless invariant violated; stage events will not correlate." >&2
     exit 1
   fi
   TICKET=$(jq -r '.ticket_id' "$CW_CTX")
   CLIENT=$(jq -r '.client // empty' "$CW_CTX")
   cw event record stage.entered \
     --correlation-id "$TICKET" \
     --payload "{\"ticket_id\":\"$TICKET\",\"client\":\"$CLIENT\",\"stage\":\"s0_intake\",\"started_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}"
   ```
   `$TICKET` and `$CLIENT` are used by every subsequent stage event emission. `$CLIENT` is the cw-context `client` (empty when the context names none); `cw event record` compares it with the context's own `client` and, when they differ or it is empty, records the event without stamping `session_id` (#3986). Because shell state does not persist across fences, a fence that finds `$CLIENT` unset re-derives it before the call with `CLIENT=$(jq -r '.client // empty' .claude/cw-context.json)`, and never sends `\"client\":\"\"` from a shell that simply lost the variable. `session_id` is deliberately not in the payload: `cw event record` fills it from `cw-context.json` (written by `cw` dispatch before spawning), because the `CW_SESSION_ID` env var does not propagate through `claude --bg` (RFC 0001 §Row 10 gap) and shell state does not persist across fences.

4. **Batch mode** (filter flags given, interactive only) is rare — the full
   procedure lives in `.claude/commands/auto-dev-intake-appendix.md`, section
   "Batch mode (interactive only)". Read it now if `$ARGUMENTS` carried filter
   flags; do not improvise the selection flow from memory. Batch mode in
   headless is undefined.

<!-- el: intake.materialize-cw-context-json -->
### Step 0d: Materialize `.cw/context.json`

After ticket fetch (single-ticket mode), snapshot the ticket and materialize the orientation context for downstream per-stage files. `cw ticket snapshot` is the only writer of `.cw/context.json` (RFC 0019 T1, #3711): it records the snapshot in the store, stamps the row's digest, and renders the file, with `materialized_by_session` taken from `.claude/cw-context.json`. Do not hand-write the file.

- **`github-issues` client:** cw fetches the issue itself; no JSON is passed.

```bash
cw ticket snapshot <n> -c <client> --json
```

- **Any other tracker (`linear`, or an unset tracker):** the model reports the ticket as one cw-defined document on stdin. `agent_authored` is never supplied here; cw computes it from each body.

```bash
cw ticket snapshot <ID> -c <client> --json --from-json - <<'CWSNAPEOF'
{
  "ticket_url": "<ticket url or null>",
  "title": "<title from ticket fetch>",
  "body": "<body from ticket fetch>",
  "comments": [{"id": "<comment id>", "author_id": "<user id or null>", "author": "<login or name>", "created_at": "<ISO8601 creation timestamp>", "body": "<comment text>", "minimized": false}]
}
CWSNAPEOF
```

**Reading the result.** `recorded: false` is not an error: the report is complete, and cw records the document later. A non-zero exit, output that is not JSON, or output without `trust` is `ticket helper failed`, whatever the comments-fetch WARN below says about continuing: exit `blocked` with `stage_reached: "stage1_pre_flight"`, `blocker.stage: "pre_flight"`, `blocker.reason: "ticket_helper_failed"`, `retry_eligible: false` and the `blocker.details` text the *Comment provenance rule* in `.claude/commands/auto-dev.md` gives, which names `cw dev-queue resolve <ticket> -c <client>` and `cw dev-queue approve <ticket> -c <client>`. A comments fetch that failed grants nothing and keeps honouring readable objections. A free-text ticket has no comments and runs nothing.

<!-- el: intake.populating-comments -->
**Populating `comments` (from a real fetch, never model initiative):** the `comments` array MUST be filled from an actual tracker fetch — never guessed, never left `[]` by default. **Each entry is an object, not a bare body string (#1794):** map the tracker's fields onto `{"author": ..., "created_at": ..., "body": ...}` **on write** — `github-issues` gives `author.login` → `author` and `createdAt` → `created_at`; `linear` gives the comment's user identity and creation timestamp. The timestamp is load-bearing: Stage 2's Pre-Stage Detector Guard compares the newest comment's `created_at` against branch HEAD's commit date to decide whether an `Auto-Dev-Stage: impl-complete` trailer is still authoritative (`.claude/scripts/check_impl_guard_staleness.py`), and a timestamp-less comment is invisible to that check.
- **`github-issues` (`cli: gh`) mode:** use the `comments` returned by the Step 3 fetch (`gh issue view <n> --json title,body,state,url,comments`), which already carries `createdAt` and `author.login`; do not re-fetch.
- **MCP-tracker mode (for example `linear`):** the list-comments operation is a **mandatory op that MUST run before Step 0d** — run it explicitly and populate `comments` from its result. Do NOT rely on model initiative to decide whether comments are worth fetching.

<!-- el: intake.key-names-are-reader-contract -->
**Key names are a reader contract.** `ticket_title` and `ticket_body` are read by `_load_ticket_context` in `src/cw/codex_review/_context/core.py`, pinned by `tests/test_auto_dev_intake_context_schema.py`; a rename must change the renderer (`cw.ticket_snapshot._render`), the reader, and that test together. `comments` entries written here are always `{author, created_at, body}` — GitHub's verbatim `createdAt`/`author.login` shape appears only in the live-fetched `.cw/impl-comments.json`.

**WARN on comments-fetch failure:** a comments fetch that exits non-zero or
returns malformed JSON is rare — emit an attention signal and continue with
`comments: []`. The exact `cw event record` call, why `stage.errored` is the
wrong event here, and the one failure shape this WARN cannot detect live in
`.claude/commands/auto-dev-intake-appendix.md`, section "Comments-fetch failure:
the WARN event and what it cannot detect". Read it now if the comments fetch
failed; do not improvise the event name or payload from memory.

Stamp `materialized_by_session` with the current `session_id` (from `.claude/cw-context.json`). This is what makes the idempotency guard below requeue-safe.

**Idempotency (requeue-safe):** skip re-fetch and re-write **only** if ALL of the following hold: `.cw/context.json` exists, its `ticket_id` matches, AND its `materialized_by_session` equals the current `session_id` (from `.claude/cw-context.json`). Otherwise — a different/missing `materialized_by_session` means a **new session is running against a reused worktree (i.e. a `requeue`)** — you MUST rerun the tracker-specific `cw ticket snapshot` command above and **overwrite** `.cw/context.json` so newly-added operator comments and resolutions reach this run. Read the existing file and compare both fields before deciding to skip.

**Changing this idempotency guard, or debugging a stale `.cw/context.json`,** is
rare — the rationale (#837) and the `.cw/context.json` vs `.claude/cw-context.json`
distinction live in `.claude/commands/auto-dev-intake-appendix.md`, section
"`.cw/context.json` idempotency: why the guard keys on the writing session
(#837)". Read it now if either applies.
