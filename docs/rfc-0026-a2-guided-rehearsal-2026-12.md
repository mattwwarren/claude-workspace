# Guided single issue: live rehearsal, 2026-12 (RFC 0026 A2)

This is the procedure for rehearsing `/guided-issue` live, and the place that says
what has not been shown yet. It belongs to #4422.

**Status: partly run.** Partly run on v1.135.0: reached PR creation in one session
(#4422). Merge and resume are not shown. Per-step cells stay `not run` until
recorded step by step. A2 is not complete until those per-step results are
recorded, and A4 must not treat it as complete before then.

For #4422's acceptance, "show proposed side effects before each phase" is read as "before
each outward side effect" (#4535).

## What the tests already show

These run the real commands against a sandbox repository and a fake `gh`:

- `cw guided` names the right phase to resume at, and does not repeat a push or a
  comment (`tests/test_cli_guided.py`).
- The skill's own `cw guided` commands, run a second time after each stop, leave the
  comment count, the origin branch and the PR count unchanged
  (`tests/test_guided_issue_resume.py`).
- The `no-arm` marker makes the check, arm and verify paths withhold auto-merge
  (`tests/test_prep_pr_finalize.py`).
- The skill text puts a stop before each outward effect and decision. It asks about
  deferrals with no ticket before the PR is created, and puts a stop before each filed issue
  (`tests/test_guided_issue_skill.py`).

They do not show that a model runs those commands, stops at a stop, waits for an
answer or follows the overrides. They do not show that GitHub, an MCP tracker or a
project ship-it behaves like the fakes. Creating the PR itself is not exercised.

## Before you start

A person runs this in a Claude Code session, after the change is merged.

- Install the merged cw and its scripts. `grep -L "no-arm"
  ~/.claude/scripts/prep_pr_finalize.py` must print nothing.
- Use a disposable GitHub repository with auto-merge allowed, a project ship-it, and
  a small open issue that changes one source file.
- Run no `cw` loop and no channel process. `cw dev-queue tasks -c <client>` must show
  no row for the ticket.
- Record the cw version and commit, the Claude Code version, and the model.

## Evidence to record each time

Record this baseline before step 1. Record it again when you stop a session, and once
more after the resumed session reaches the same point.

- The number of agent-authored comments on the issue, and their URLs:
  `gh issue view <n> --json comments`. Count those whose body has the
  `cw-agent-authored` marker.
- The branch on origin: `git ls-remote origin <branch>`.
- The PRs:
  `gh pr list --head <branch> --state all --json number,state,headRefOid,autoMergeRequest`.
- `cw guided status <n> -c <client>`.

To stop a session, close it. To resume, open a new session in the ticket's worktree
and run `/guided-issue <n>`. If the worktree was switched in place in a
harness-created directory, keep it when you close the session (step 13).

## Steps

| Step | Stop the session at | Evidence to record | A duplicate or failure looks like | Result |
| --- | --- | --- | --- | --- |
| 1 | Each remaining stop, without closing the session | The preview, your reply, the artifacts shown and one report line per phase | An outward, host or decision effect before your reply, or two effects for one reply | not run |
| 2 | After the plan comment, before the next answer | Comment count and URL, before and after the resume | A second comment with the plan | not run |
| 3a | After the implementation commit, before its push | Origin branch and `git log`, before and after | A push with no stop, or a second implementation commit | not run |
| 3b | After that push, before the phase is recorded | Origin branch and `git log`, before and after | A second implementation agent or commit, or another push | not run |
| 4 | After Review | `.cw/guided-state.json` and the comments | Reviewers run again on an unchanged commit, or a comment is repeated | not run |
| 5 | In Finalize, after a push and before the PR is created | The tip, the reviewed commit, the comments and the PR list | The resume skips Review on a moved tip, repeats a comment, or creates two PRs | not run |
| 6 | After the PR is created, before the link comment | The PR list, the PR body and the comments | A second PR, two link comments, or a repeated body section | not run |
| 7 | The end of the run | `gh pr view <n> --json state,baseRefName,headRefOid,autoMergeRequest` and `no-arm status` | `autoMergeRequest` is not null, or the PR is merged | not run |
| 8 | A review with a forced MUST_FIX finding, before the fix is pushed | The fix commit, the stop, and the origin branch | No way forward, or a push with no stop | not run |
| 9 | A diff that changes UI files, at "Capture now" | How the capture agent was spawned | A second worktree, or a session that hangs | not run |
| 10 | A repository with `pr.tool: local` | The diff, the merge command and the PR list | A PR is created, or the merge is run for you | not run |
| 11 | After the run | `cw dev-queue tasks -c <client>` | A row for the ticket | not run |
| 12 | A review that defers two findings, at the `review-debt` stop. Choose to file, then stop the session after the first issue | `gh issue list --label review-debt --state all --json number,title,url`, `.cw/deferred-findings.md` and the PR list, before and after the resume | No question about the deferrals, an issue filed with no stop of its own, two issues for one go, a second issue for the same deferral, or a PR created before the question | not run |
| 13 | Start with `claude -w` and run `/guided-issue <n>`. After the switch and Intake, exit the session | The switch report, `git worktree list`, the branch list, and whether the harness keeps the worktree and branch | A second worktree, a request to relaunch, or a stop before the switch | not run |

For step 8, plant a clear defect in the implementation commit, such as a missing case
that the issue names.

For step 12, run it once more and choose to continue without tickets: no issue is filed and
the PR is created. With no deferral, the `review-debt` stop does not appear.

## Recording the results

Post one comment on #4422 with the versions, and for each step `worked` or `failed` with
the evidence. Redact client names, repository names and local paths first. Then replace the
`not run` cells here with the outcome and the date. A step that was skipped stays
`not run`.

## Untested until recorded

- Every step above.
- A tracker reached through MCP. The skill only compares the comments that the session
  fetched.
- `/review-monitor` against the `no-arm` marker, including after the worktree is removed.
- Codex and OpenCode. The skill supports Claude Code only.
