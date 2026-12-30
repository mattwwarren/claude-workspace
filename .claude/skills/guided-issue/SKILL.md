---
name: guided-issue
description: "Work one ticket through intake, plan, implementation, review and finalize, stopping for your go before anything leaves this machine, changes host setup or needs your decision. Use for a first cw run or to inspect every phase."
argument-hint: "<ticket-id>"
---

# Guided issue

Work one ticket through the five existing phases in this session. Before anything
leaves this machine, changes host setup or needs a decision, say what is about to
happen and wait. Run every other step and report it. No dispatcher, dev-queue row
or event server is involved.

The phases are Intake, Plan, Implement, Review, Finalize, in that order. Each is
an existing doc under `.claude/commands/`. Follow the doc as written, except for
the overrides below. This skill decides only where to stop, which phase-doc
prompts it replaces, what replaces a remote write, and where to resume.

Claude Code only. Codex and OpenCode are not supported. This flow has been run live
on v1.135.0 up to PR creation, in one session. The merge and a resumed run have not
been shown.

## Rules

- **One answer releases exactly one stop.** An answer never carries over to the
  next stop, even when the person sounds sure about the rest. Anything other than
  a clear go means stop.
- **A stop precedes anything that leaves this machine, changes host setup or needs
  your decision.** At a line that starts with **STOP**, show the preview, ask, and
  end the turn. Run what follows only after a go. The three reasons:
  - Something leaves the machine: a push, a tracker or PR comment, a PR create or
    body edit, a label, a filed issue, a review-monitor registration.
  - Host setup outside this run's worktree changes: client registration, applying
    an automation change.
  - The person must decide: the plan, PR or local result, another fix cycle past
    the cap, which review debt to file.
- The `.cw/` exclude line, the no-arm marker and the ticket snapshot are run
  bookkeeping and take no stop, even though they are written outside the worktree.
- **Report, do not ask.** A step with no STOP, and with no phase-doc question left
  after the list below, runs at once. Then one line says what ran, the result and
  what is next. Each phase ends with such a line.
- **Each remote write has its own stop:** a push, a comment, a PR, a PR edit, a
  label, a filed issue.
- If a phase doc reaches a remote write, or a host setup or configuration change,
  that has no stop below, stop for it anyway and name it.
- **A push stop needs something to send.** It applies only when there is a commit
  origin lacks. For this ticket's branch, that is `unpushed` above 0 in
  `cw guided status`. Otherwise there is nothing to send and no stop.
- **No push to an armed PR.** Before every push to a branch that has a PR, at any
  push stop, read `gh pr view <pushed-branch> --json autoMergeRequest`.
  `<pushed-branch>` is the branch being pushed: `<branch-name>` for this ticket,
  and that PR's `headRefName` for a fix to another PR (Step H2 of the hygiene
  sweep, or Fix at the Step 4a open-PR prompt). Read it after the go, just before
  the push, because a person or a GitHub workflow can arm the PR at any time. If
  it is not null, stop, tell the person, and ask them to turn auto-merge off
  themselves on that PR's page. Push nothing to that branch until it is null.
- **A subagent cannot stop for the person.** Put this line in every agent prompt:
  "Commit if the phase needs it. Never push, never post a comment, and never
  create or edit a PR." The main session does those, each after its stop.
- Never write a merge, gate or lane setting yourself, except the one the `client` stop names.
- **Automation is offered once, and only the person saves it.** Offer it only in
  [Offer automation](#offer-automation), after a complete run. Never run `cw guided apply`
  or `cw guided undo`, whatever words the person uses for their go. Print the command and
  let them run it. Never edit `clients.yaml` to make the change another way.
- Never add this ticket to the dev queue, and never start a queue loop or a
  channel server. Skip any step of a phase doc that needs a dev-queue row.
- One ticket per run. There is no headless mode and no result sentinel.
- A `.claude/cw-context.json` found in this worktree belongs to an earlier run. Never
  take a client, ticket, headless flag or review mode from it.

**Phase-doc prompts this skill replaces.** Do what is listed here instead of
asking them.

- Checkpoint 1, plan approval: ask at `plan-comment`. Reason: one go approves and
  posts the plan.
- Checkpoint 2, large-scope implementation approval: report and go on. Reason:
  review is an agent run, and nothing leaves the machine.
- Step 3 adjudication confirmation and the "Interactive-only adjudication gates":
  report the findings and decisions. Reason: blocking findings go to the fix loop,
  and `review-push` and `pr-create` guard what leaves.
- Step 3b ask before the fix agent: spawn it. Reason: the agent only edits and
  commits locally.
- Step 3b ask before the push: ask at `review-push`. Reason: same question, one
  stop.
- Step 3b.5 cycle-5 question: ask at `fix-cap`. Reason: it is still a real
  decision, and its choices are reworded for a run with no queue.
- Step 4b ship summary, "Create PR": ask at `pr-create`. Reason: the publish
  choice was made at Intake, and `pr-create` asks before the PR exists.
- Step 4d step 2a, unfiled deferrals: ask at `review-debt`. Reason: the step is
  not run, because it needs a dev-queue row.
- `/prep-pr` "Commit them now": yes. Reason: it is a local commit.

Placeholders: `<client>` is the cw client registered for this repository,
`<branch-name>` is `<prefix>/<ticket-id>` (the client's `feature_branch_prefix`,
default `dev`).

`<base>` is, once the client is registered, the `base` that `cw guided status` or
`switch-check` prints. Use it wherever a phase doc names `<base>` or the default
branch. Do not read it from `origin/HEAD` or `.claude/cw-context.json`; in a shell
fence that does, substitute `<base>`. At the `client` stop, before any client is
registered, `<base>` is the branch `origin/HEAD` points to; when that is unset,
ask the person which branch it is. Show it in that stop's preview.

## Start here, every time

Run this first, on a new run and on every resume:

```bash
cw guided status <ticket-id> -c <client>
```

It only reads. Pass `--no-pr` when `origin` is not on GitHub. If it exits
non-zero, show the message and fix the cause; do not guess the state. If the
client is not registered yet, start at Intake.

Go to the phase that `next` names:

- `worktree` or `intake`: [Intake](#1-intake). Intake is repeatable, because each
  step looks for its own result first.
- `plan`: [Plan](#2-plan). When `cw_files` already contains `plan.md`, do not rerun
  planning: do **review and write** from [Plan](#2-plan) on the file, then go to the
  `plan-comment` stop, then record. Step 1f skips a station whose marker is
  current, so a reviewed plan reaches the stop unchanged.
- `implement`: [Implement](#3-implement). When `impl_trailer` is true the
  implementation agent already finished. Never spawn it again. With `unpushed`
  above 0 go to the `implement-push` stop, otherwise go to the gates after it.
- `review`: [Review](#4-review). With `unpushed` above 0, go to the `review-push`
  stop first and then review the pushed tip.
- `finalize`: [Finalize](#5-finalize).
- `finalize_open_pr`: [Resume with an open PR](#resume-with-an-open-pr).
- `local_result`: [Local result](#local-result).
- `stop`: the PR is merged or closed. Say so and end. When it is merged and
  `recorded.finalize` is null, also say that the run was not recorded as complete, so
  there is no automation offer.

## 1. Intake

Doc: `.claude/commands/auto-dev-intake.md`, then the PR Hygiene Sweep in
`.claude/commands/auto-dev.md`.

Fetch `origin` first. Intake then reads the ticket, the open PRs and the setup.

```bash
git fetch origin
```

### Where it runs

The run happens in a linked worktree on `<branch-name>`. Reuse an existing
worktree or branch. If this session is already in a linked worktree on
`<branch-name>`, go to the `.cw/` ignore check below.

Otherwise ask cw whether this directory can be switched to that branch. It only
reads. Leave out `-c <client>` when no client is registered.

```bash
cw guided switch-check <ticket-id> -c <client>
```

If the command does not exist, cw is too old: stop. If it exits non-zero for any
other reason, show the message and stop: run neither `git switch` nor
`git worktree add`.

When `holder` is null, switch this directory at once. Switch only when `allowed`
is true.

```bash
git switch --no-track --no-overwrite-ignore -c <branch-name> origin/<base>
```

When `branch_exists` is true, run `git switch --no-overwrite-ignore <branch-name>`
instead. If git refuses because a file would be overwritten, show the message and
stop: do not move or delete the file. Then rerun
`cw guided status <ticket-id> -c <client>` if the client is registered. Then
report the directory, the old branch or detached commit, the new branch, and that
the old branch is kept, and continue in this session. Do not ask for a new one.
Warn the person:

> Claude Code may remove a worktree it created when you exit, and ignored `.cw/`
> files do not count as work. Keep the worktree if asked; a clean, unnamed session
> may be removed without asking. Commits and the PR stay, but a resumed run starts
> again at Intake.

When `holder` is set, neither create nor switch. If the reason says the main
checkout holds the branch, ask the person to switch the main checkout to another
branch first, whether or not this session is in it, and then rerun the command.
Otherwise ask the person to open a session at `holder` and run
`/guided-issue <ticket-id>` there. End here.

When `allowed` is false and `holder` is null, create a new worktree. Put this in
the closing message, with the new path and branch:

> This directory cannot be switched to `<branch-name>`: <every entry of
> `reasons`>. A new worktree is needed, and this session cannot move into it.

Leave out `--no-track`, `-b` and `origin/<base>` when the branch already exists.
Run it on its own. Never join it to a `cd` into the new worktree: a
worktree-isolated session refuses that.

```bash
git worktree add --no-track -b <branch-name> <worktree-path> origin/<base>
```

Then ask the person to open a session in it and run `/guided-issue <ticket-id>`
again. End here.

Check that `.cw/` is ignored, from the worktree this session is in:

```bash
git check-ignore .cw/plan.md
```

Only when it is not ignored, append a newline and then `.cw/` to the repository's
shared `info/exclude`, which is never committed, and report it. The newline keeps
`.cw/` off the last pattern, and leaves a blank line when the file already ends
with one.

```bash
printf '\n.cw/\n' >> <git-common-dir>/info/exclude
```

### Preflight

**STOP `client`.** Only when no client is registered for this repository. Preview:
two writes. It adds one entry in this machine's `clients.yaml`. It also writes
`.claude/project-config.yaml` with `pr.auto_merge: false` in the main checkout
when the repository has no merge setting yet. An existing setting is not
overwritten. It starts no service. If the person declines, stop the run.

```bash
cw init <client> --path <main-checkout> --branch <base> --no-onboarding
```

Then check the following. All of it only reads.

```bash
cw guided --help
cw review decided --help
cw review adjudicate --help
cw review converge config
gh repo view --json nameWithOwner,viewerPermission
```

- `cw review decided --help` must list `--no-row-plan`, and
  `cw review adjudicate --help` must list `--no-debt-filing`. If one is missing or a
  help fails, cw is too old: stop.
- Every copy of the finalize script that exists must know `no-arm`. This command
  prints each copy that does not. If it prints one, publishing is off until that
  copy is updated:

```bash
grep -L "no-arm" .claude/scripts/prep_pr_finalize.py scripts/prep_pr_finalize.py ~/.claude/scripts/prep_pr_finalize.py
```

- Below, `<finalize-script>` is the first of those copies that exists.
- A project ship-it command must exist, and it must arm auto-merge only through
  `arm-automerge`. Read it. If it merges or arms a PR directly, publishing is off.
- Whether arming is allowed, read from the setting:

```bash
<finalize-script> check-automerge-allowed --repo-path <worktree-path>
```

  Exit 2 means the setting cannot be read: publishing is off, and say so now. Exit
  0 or 1 does not block publishing.
- Report who can merge, from `viewerPermission` and the checks in Step 8 of
  `.claude/commands/setup.md`. Say that nothing here stops a person with merge
  rights from merging.
- Say that this run uses blocking review and the built-in reviewers. Clean mode and
  `review.engine` apply only to dispatched runs.
- Run the Origin Sync Check as written.
- Run the PR Hygiene Sweep as written. The person picks the fixes in Step H2. The
  agent run and local commits of a fix take no stop.
- Each remote write inside a fix takes its own stop: every push and every reply
  comment.
- Before each such push, after the go, read
  `gh pr view <pushed-branch> --json autoMergeRequest`, where `<pushed-branch>` is
  that PR's `headRefName` from Step H1, not this ticket's branch. Push only when it
  is null.
- Each issue or label in Step H3 takes its own stop.

Only when the client declares `worktree_setup`, run its commands. They run on this
machine in this worktree. Report the commands that ran and their result. If it
fails, show the message and end the run.

```bash
cw worktree setup -c <client>
```

Save the ticket and its comments to cw's local store and to `.cw/context.json`,
and report what was saved. For a tracker other than GitHub, use the form in Step 0d
of the Intake doc.

```bash
cw ticket snapshot <ticket-id> -c <client> --json
```

In its `trust.comments[]`, each entry is `{id, binding, reason}`: only the one with
`binding: true` directs the run, as the pre-flight resolutions.

### Publish, or keep the result local

Ask whether this run ends in a PR or in a local result. The person chooses. The
default is a PR, or the local result when `pr.tool` is `local` or `origin` is not
on GitHub. If publishing is off, only the local result is available. With no
`origin` remote at all, stop: later phases need a pushed branch.

This is a question: show the ticket, its dependencies, the base, the branch and the
preflight results. For a PR, also say that a no-arm marker in the git directory will
stop cw from arming auto-merge for `<branch-name>` and changes no setting. Ask, end
the turn and wait.

After the answer, only when publishing, set the marker:

```bash
<finalize-script> no-arm set --repo-path <worktree-path>
```

Confirm that it prints `"marked": true`:

```bash
<finalize-script> no-arm status --repo-path <worktree-path>
```

Then record the choice, with `pr` or `local`. This is the last Intake step, so a
run that stops earlier starts Intake again.

```bash
cw guided record <ticket-id> -c <client> --phase intake --result <pr|local>
```

**Report:** what Intake ran, the result and that Plan is next.

## 2. Plan

Doc: `.claude/commands/auto-dev-plan.md`.

Planning and plan-review agents run, and they write `.cw/plan-draft.md` and
`.cw/plan.md`.

**Review and write** means: run Steps 1e and 1f, then from Step 1g run only the tier
re-verification and the write of `.cw/plan.md`. The written file carries the signoff
markers. Do this before every `plan-comment` stop.

Overrides:

- Skip `record-plan-decisions`. It needs a dev-queue row; Review reads the plan file
  instead.
- Do not ask at Checkpoint 1. Do **review and write**, then ask at `plan-comment`.
- Do not make Step 1g's tracker post there: the post happens at the `plan-comment`
  stop, with the `cw guided comment` command below, not with the tracker directly.

**STOP `plan-comment`.** Preview: the comment, which is `.cw/plan.md`, the files in
scope, the forbidden areas and the acceptance test. A go approves the plan and
posts it. On "adjust", first remove both the `plan-spec-reviewed` and
`plan-soundness-reviewed` marker lines from `.cw/plan.md`. Then re-plan, do
**review and write** again, and only then show this stop again.

```bash
cw guided comment <ticket-id> -c <client> --kind body --body-file .cw/plan.md
```

It posts nothing when the same comment is already there. Show the `url` it prints,
then record the phase:

```bash
cw guided record <ticket-id> -c <client> --phase plan
```

**Report:** what Plan ran, the result and that Implement is next.

## 3. Implement

Doc: `.claude/commands/auto-dev-impl.md`.

An agent edits files, runs tests and commits on `<branch-name>` in this worktree.

Overrides:

- The agent does not push. Its last commit still carries the
  `Auto-Dev-Stage: impl-complete` trailer.
- Push from this session with the command below.

**STOP `implement-push`.** Preview: the commits that go to `origin/<branch-name>`;
what the implementation agent was given (the plan file, the branch and worktree,
the "Commit if the phase needs it..." line, and anything else added to its prompt);
the diff stat; and the test output.

```bash
cw guided push <ticket-id> -c <client>
```

It is a plain push, never forced, and it does nothing when `origin` already has
this commit. If a slow pre-push hook outlasts the command, run `cw guided status`
again before you do anything else.

Run the Step 2.5 gates. If a gate needs another commit, stop at `implement-push`
again. Then record the phase and show the pushed commit:

```bash
cw guided record <ticket-id> -c <client> --phase implement
```

**Report:** what Implement ran, the result and that Review is next.

## 4. Review

Doc: `.claude/commands/auto-dev-review.md`.

Report which reviewers ran and on which commit.

Overrides:

- Fill the `## Decided Constraints` block from the plan file:

```bash
cw review decided <ticket-id> -c <client> --no-row-plan .cw/plan.md
```

- Review is blocking here, whatever `cw review converge config` prints. Never run
  `cw review converge record-round`, which can file review debt on its own.
- Adjudicate only with
  `cw review adjudicate --no-debt-filing --deferred-findings-out .cw/deferred-findings.md -`,
  with no `-c` or `--ticket`. Skip the review-debt filing step of Checkpoint 3a: no
  `cw review debt` command and no filing on a tracker. Finalize asks about the
  deferrals that have no ticket.
- In Step 3b, take the branch for a run with no context file: the fix agent runs in
  this session, and no handoff is recorded. Spawn it without asking; its one ask
  before the push is the `review-push` stop below.
- In the fix agent prompt, drop every push instruction of Step 3b. It commits only,
  and the push happens at the `review-push` stop.

Show the rules that were loaded, the findings and what you decided on each. Each
review round and fix cycle gets one report line with the findings, the decisions
and the new diff.

**STOP `review-push`.** Before every push of review fixes. Preview: the commits,
the findings they fix, those rejected or deferred with reasons, and the diff.

```bash
cw guided push <ticket-id> -c <client>
```

Review the pushed commit again, as Step 3b says.

**STOP `fix-cap`.** Only when a blocking finding remains after the fifth fix cycle,
which is the cap of five fix cycles. Preview: the finding, and what the five cycles
already tried. Ask: another cycle, or end the run. A go for another cycle runs one
cycle in this session, with its own `review-push` stop; if a blocking finding still
remains after its re-review, stop at `fix-cap` again. On "end the run", or without a
clear go, report the finding, do not record Review, and end.

**STOP `review-comment`.** Only when the review doc asks for a tracker comment, such
as operator-actionable findings. Write the text to `.cw/review-comment.md` with the Write tool.
Preview: that text.

```bash
cw guided comment <ticket-id> -c <client> --kind body --body-file .cw/review-comment.md
```

When no blocking finding is left, record the phase:

```bash
cw guided record <ticket-id> -c <client> --phase review
```

The record covers exactly this commit. Any later commit, including one from
Finalize, makes a resume run Review again.

**Report:** what Review ran, the result and what is next.

If this run keeps its result local, go to [Local result](#local-result).

## 5. Finalize

Doc: `.claude/commands/auto-dev-finalize.md`.

Changelog edits, local commits and gate runs need no stop.

Check the marker before any push or PR:

```bash
<finalize-script> no-arm status --repo-path <worktree-path>
```

When it prints `"marked": false`, set the marker again, run the status command
again, and require `"marked": true` before any push or PR. Report that it was
missing and was set again, and give the release command under
[Show the result](#show-the-result) without running it. Do not push or create a PR
without the marker.

```bash
<finalize-script> no-arm set --repo-path <worktree-path>
```

### Deferrals with no ticket

Do this before anything creates or updates the PR. Do not run Steps 2a and 2b of
Step 4d. Their `cw review debt` commands need a dev-queue row, which this run does not
have. This section replaces them.

Read `.cw/deferred-findings.md`. List every deferral that has no `ticket:` line, with
its severity, file, summary and rationale. A missing file means there are none. If there
are none, go on without a stop.

**STOP `review-debt`.** Only when that list is not empty. Preview: the list. Ask whether
to file them as issues or to continue without tickets. This answer files nothing.

- **Continue without tickets:** file nothing. The deferrals stay in
  `.cw/deferred-findings.md` and in the PR body, and the next hygiene sweep can file them.
- **File them:** use the filing path of the hygiene sweep, item 4 of Step H3 in
  `.claude/commands/auto-dev.md`: its bar, its duplicate search and one `review-debt`
  issue per deferral. The skill files nothing by itself. On a tracker other than GitHub,
  use the tracker's own tool behind the same `debt-file` stop, and skip the commands below.

Look for duplicates first. For each deferral, search every open issue, labelled or not,
for its file or summary terms, without single quotes. Read a likely match. Both commands
only read:

```bash
gh issue list --state open --search '<search-terms>' --json number,title,url
gh issue view <number> --json title,body
```

If an open issue already covers a deferral, do not file it. Record that issue's URL as
described below.

Then check for the label. This only reads:

```bash
gh label list --search review-debt --json name
```

**STOP `debt-label`.** Only when an issue will be filed and no label is named exactly
`review-debt`. Preview: the new label.

```bash
gh label create review-debt --description "Review finding deferred during cw review"
```

For each deferral, write the body to `.cw/debt-issue.md` with the Write tool: the file,
the rationale, and a link to the PR. When there is no PR yet, name `<ticket-id>` and
`<branch-name>` instead. Leave out secrets and local paths. The title is the summary,
without single quotes.

**STOP `debt-file`.** Before every issue. Preview: the title, the body and the label of
this one issue. One go files one issue. Stop again for the next one. If the person
declines an issue, leave that deferral without a ticket and go to the next.

```bash
gh issue create --title '<issue-title>' --body-file .cw/debt-issue.md --label review-debt
```

After each issue, add `ticket: <issue-url>` as the last line of that entry in
`.cw/deferred-findings.md`, indented like its other lines. A resume then skips it, and so
does the hygiene sweep. If an open PR's body already lists the deferral, add the same line
there at the `pr-body` stop.

### Publish

Overrides:

- Do not spawn the Step 4c agent. Run
  `/prep-pr --skip-review --base <base> --title "<title>"` and the project ship-it
  in this session, so that each remote write can stop. Run the Step 4c verify,
  Step 4c.5 and Step 4d as written.
- Skip Steps 2a and 2b of Step 4d. The section above replaced them.
- Do not run item 4 of Step 4d, which posts its own PR-link comment, including on a
  resume with an open PR. The `pr-link` stop below replaces it.
- Before you write the review adjudication into the PR body, read the body. With no
  `## Review adjudication` section, append it. When the section is there and
  `.cw/deferred-findings.md` has entries the body lacks, replace that section at the
  `pr-body` stop, and never add a second one. Keep every entry and `ticket:` line the
  body already has. When nothing is missing, write nothing.
- A message that auto-merge is disabled here means the marker, not the setting.

**STOP `finalize-push`.** Before every push that `/prep-pr` or ship-it reaches.
Preview: the commits, the changelog changes and the gate results. Use this command
in place of theirs:

```bash
cw guided push <ticket-id> -c <client>
```

Look for a PR just before creating one. If `pr` is not null, do not create another;
go to [Resume with an open PR](#resume-with-an-open-pr).

```bash
cw guided status <ticket-id> -c <client>
```

**STOP `pr-create`.** Preview: the title, the body and the base. When there is
review adjudication to add, say that the section is not in this body yet and is
added next at the `pr-body` stop.

**STOP `pr-body`.** Before every edit of the PR body. Preview: the text that is
added.

**STOP `monitor`.** Only when a step registers the PR with a review monitor.
Preview: what is registered.

**STOP `pr-link`.** Write one line with the PR URL to `.cw/pr-link.md` with the Write
tool. Preview: that comment.

```bash
cw guided comment <ticket-id> -c <client> --kind pr-link --url <pr-url> --body-file .cw/pr-link.md
```

Follow Stage 5 for CI and first review feedback.

**STOP `ci-push`.** Before every push of a CI or review fix. Preview: the commits.
After the go, read `gh pr view <branch-name> --json autoMergeRequest` as the armed-PR
rule says, and push only when it is null.

```bash
cw guided push <ticket-id> -c <client>
```

### Show the result

```bash
gh pr view <branch-name> --json number,url,state,baseRefName,headRefOid,autoMergeRequest
git rev-parse HEAD
git diff origin/<base>...HEAD --stat
```

All four must hold: the state is `OPEN`, the base is `<base>`, `headRefOid` equals
`HEAD`, and `autoMergeRequest` is null. If one does not, report it and ask. A person
or a GitHub workflow can still arm or merge the PR.

Say that the marker stays. If the person later wants cw to arm this branch, they run
`<finalize-script> no-arm release --branch <branch-name>` themselves. Do not run it.

When all four hold, wait for CI to finish and confirm on the PR page that it passed. The
record command does not catch a required check that has not registered yet. If a check
failed or was cancelled, report it and end. If you stop waiting while checks are still
running, still run the command below: it refuses and says how to get the offer later.
Record the run as complete:

```bash
cw guided record <ticket-id> -c <client> --phase finalize
```

If the person has already merged the PR, say so, end the run and offer nothing: a run is
recorded as complete only while its PR is open. If the command refuses because no required
checks were reported for the PR head, tell the person that cw cannot tell whether the run
was clean, and that a repository without CI gets no automation offer after a PR run, then
end. A local result is not affected.

If the command refuses because required checks are still pending, show the message. The
offer is not used up: once the checks finish green, the person can have the run recorded
with the command above and run `cw guided offer <ticket-id> -c <client>` again. End here.

If the command refuses for any other reason, including failing or cancelled checks, report
it and end.

**Report:** what Finalize ran, the result and what is next.

When it succeeds, go to [Offer automation](#offer-automation).

## Resume with an open PR

Do not run Intake again, and never create a second PR. Follow the interactive path of
the Pre-Stage Detector Guard in the Finalize doc: reuse the PR, skip Step 4c, then run
Step 4c.6, Step 4d and Stage 5.

Before any push, read `gh pr view <branch-name> --json autoMergeRequest`. The marker
stops new arming only. If it is not null, stop, tell the person, and ask them to
turn auto-merge off themselves on the PR page. Push nothing until it is null.

Start at the marker check in [Finalize](#5-finalize) and keep every stop and override
there. If `unreviewed_commits` is above 0, show those commits and offer Review first.

## Local result

Stop after Review. Do not create a PR. The branch is on `origin`, because Review needed
a pushed commit. Show the branch, the diff, the review findings and decisions and the
merge command. The person runs the merge.

```bash
git diff origin/<base>...<branch-name>
```

The merge command to show, from `<base>`: `git merge <branch-name>`.

Then go to [Offer automation](#offer-automation).

## Offer automation

Only after a complete run: `record --phase finalize` succeeded, or the run kept a local
result and you have shown the diff and the merge command. Never after a partial, failed or
abandoned run. If a command here exits non-zero, show the message and end. When `offer`
refuses because required checks are still pending, also say that the offer is not used up:
the person can run `cw guided offer <ticket-id> -c <client>` again once the checks finish.

```bash
cw guided offer <ticket-id> -c <client>
```

- `already_offered`: say nothing about automation, and end.
- `not_yet`: show `message` and every entry in `blocking`, and end.
- `offered`: show `handoff`. When `merge_policy.warning` is not null, show it word for
  word. Then ask the question below.

> You have completed a guided run for `<client>`. cw can run some or all of these stages on
> future tickets without stopping. Nothing is selected.
>
> - `plan`: there is no queue stop before planning, so choosing it changes nothing by itself
> - `implement`: start implementation without your approval
> - `review`: start review without your approval
> - `finalize`: start finalize without your approval
>
> Answer with the stages to automate, `all`, or `keep` to keep your current settings. If
> you name stages or `all`, every stage you leave out gets a stop, except `plan`, which has
> no queue stop to add.

When `merge_policy.verified` is true and the run ended in a PR, add: "cw will still open a
pull request for you to review the diff and decide whether to merge." For a local result,
add: "This run ended on the branch `<branch-name>`. Inspect it with `diff_command`; you run
the merge."

Silence, a dismissal or an unclear answer changes nothing: end the run. Otherwise run the
one command that matches the answer. Repeat `--automate` once for each named stage.

```bash
cw guided preview <ticket-id> -c <client> --keep
```

```bash
cw guided preview <ticket-id> -c <client> --all
```

```bash
cw guided preview <ticket-id> -c <client> --automate <stage>
```

- `dismissed` or `unchanged`: say that nothing changed, and end.
- `unenforceable`: show the `unenforceable` entries, say that cw will not save this choice,
  and ask for another answer.

**STOP `automate-apply`.** Only when `preview` reports `preview`. Preview: the `diff`, the
stops before and after, every `still_stops` entry and every note. Say that
`cw guided apply` is a command the person runs, and ask whether this is the change they
want. After a go, print `apply_command` exactly as `preview` gave it, tell the person to
run it in their own terminal, and end the run. Do not run it.

To go back later, the person runs `cw guided undo <ticket-id> -c <client>` themselves. It restores the keys that were changed and leaves any key edited since.

## Comments on another tracker

`cw guided comment` posts only to GitHub. For a tracker reached through MCP, at each
comment stop above:

1. Write the redacted comment to local files:

```bash
cw post-comment <ticket-id> -c <client> --body-file <body-file> --emit-only --out-dir .cw/guided-comment
```

2. List the ticket's comments with the tracker's tool. Save them to
   `.cw/guided-comments.json` as a JSON list of objects with `body` and `url`.
3. Ask whether each part is already there. This posts nothing:

```bash
cw guided comment <ticket-id> -c <client> --kind body --body-file .cw/guided-comment/part-1.md --comments-json .cw/guided-comments.json
```

4. Only when it prints `"present": false`, and after the go for that stop, post the
   part with the tracker's tool. If the list cannot be fetched, post nothing.

Repeat steps 3 and 4 for every `part-<n>.md` file that step 1 wrote, in number order,
each with its own file in `--body-file`. Each part is its own comment with its own go.

For the PR link, use `--kind pr-link --url <pr-url>` in step 3.
