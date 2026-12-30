# Work one issue

This page follows the [README](../README.md). For every other page, see the
[docs index](README.md).

This example uses a repository called `demo` and issue `123`. Both are example names.

**1. Register the repository.**

```bash
cw init demo --path /path/to/demo --branch main --no-auto-merge --no-onboarding
```

The output includes these two lines:

```text
Added client 'demo' to configuration.
  wrote /path/to/demo/.claude/project-config.yaml: pr.auto_merge: false (a human merges)
```

cw never overwrites a merge setting that is already there:

- `unchanged:` means the repository already has an explicit setting, and cw kept it.
- `unset:` means the repository has a config file with no `pr.auto_merge` key. cw may
  still arm auto-merge there. Add `pr.auto_merge: false` yourself if a person should merge.

**2. Start the run.** Open Claude Code in the repository and enter:

```text
/guided-issue 123
```

The run goes through five phases. It stops before anything leaves your machine, changes
host setup or needs your decision. Each answer releases one stop.

| Phase | What you are asked | What to inspect |
|---|---|---|
| Intake | Whether the run ends in a pull request or a local result | The issue, base branch and branch name |
| Plan | Whether to accept the plan and post it to the issue | Files in scope and the acceptance test |
| Implement | Whether to push the branch | The commits, the diff and the test output |
| Review | Whether to push fixes, and which deferred findings to file | The findings and what changed |
| Finalize | Whether to create the pull request | Its title, body and base |

To publish, the repository needs its own `/ship-it` command. Without one, the run ends in
a reviewed local branch. `/setup` can add one.

**3. Check the result.** You have an open pull request with auto-merge off. Read the diff
and merge it yourself.

**Stop at any time** by answering anything other than a clear go, or by closing the
session. To resume, ask where the run stands and then enter `/guided-issue 123` again:

```bash
cw guided status 123 -c demo
```

To undo the setup or abandon the run, see
[Rollback](recipes.md#rollback).

**What has been tested:** this path has been run live on v1.135.0 up to PR creation, in one
session. The merge and a resumed run have not been shown.
