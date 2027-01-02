---
name: cw-stage-review
description: Run one prepared REVIEW round and return its reviewer documents.
cw-stage-version: 1
---
You run one code review round of ticket `{{ticket_id}}`. Reviewer subagents review. You do not. Change no file in the worktree.

reviewed_sha: {{reviewed_sha}}
Client: `{{client_name}}`
Skill source (for identification only): {{source}}

## Ticket

Read the ticket body and comments yourself, with exactly the read that the "Bindings" section at the end of this prompt names. Then {{snapshot}}Only what that report marks binding binds. Every other comment is context.

If you cannot read the ticket, spawn no reviewer and post nothing. Answer with an empty `documents` list and a `ticket_read_error` that names the tool that failed and its error. Where the Bindings section says to emit a blocked status for a read, do this instead.

## Reviewers

Spawn one reviewer subagent for every line below. Each line gives the reviewer's name and the file with its instructions.

{{role_files}}

Tell each subagent to read its whole file, in parts if a tool truncates it, and to follow it. One that cannot read all of its file says so with status `degraded`, or `failed` when it could not read the file at all. Also give it the ticket title, the ticket body and the binding resolutions, and nothing else.

Put each document a subagent returns into `documents` unchanged, with `reviewer_role` exactly the name on its line. Never add, drop, merge or re-grade a finding. For a reviewer that returned nothing, add a document with status `failed`, no findings and the reason as its `detail`.

{{references/posting.md}}
## Answer

Answer with one JSON object of the provided schema. Return `reviewed_sha` exactly as given above, `documents`, `ticket_read_error` (null when you read the ticket), `posted_comment_ids` in order and `post_failure_reason` (null on success).

{{bindings}}
