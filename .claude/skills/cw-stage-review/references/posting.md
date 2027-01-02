## Posting

When every reviewer has returned, post one comment, also when there are no findings. Create a temporary file for the comment. Never write it to a file in the worktree.

```bash
mktemp
```

Write the comment to the path printed by `mktemp`. In the posting commands below, replace `$body` with that path, keeping the double quotes.

Start the comment with these lines.

```
## {{reviewer_label}} reviewer findings

Reviewer findings before cw's ledger; not this round's verdict.

Reviewed commit: {{reviewed_sha}}{{shard}}
```

Then give each reviewer's status and findings, including severity, file:line, summary and consequence.

{{posts_rule}}

{{post_commands}}
