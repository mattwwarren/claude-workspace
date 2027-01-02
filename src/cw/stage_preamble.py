"""The shared stage preamble and the rule sentences it carries.

The opencode prompts (:mod:`cw.opencode_runner`) and the codex contract renders
(:mod:`cw.contract_manifest._render`) both open with :func:`_stage_preamble`.
The review recipes and the codex fix loop quote single rules from here.

Text only: this module imports nothing from ``cw``.
"""

from __future__ import annotations

from typing import Final

# #1418: the one shared-stash rule sentence. It rides the preamble, which the
# opencode prompts and the codex contract renders (contract_manifest._render)
# both reuse, so the opencode and codex workers get it too. The
# stash stack is one reflog shared by every worktree, hence "pop" is unsafe.
GIT_STASH_RULE: Final = (
    "Never run `git stash`, `git stash pop` or `git stash clear`: the stash "
    "stack is shared by every worktree of the repository, so a pop can apply "
    "another session's work and an unrecovered stash silently loses yours. "
    "Set work aside with a temporary WIP commit instead."
)

# #3029: a `pgrep`/`pidof` wait loop matches every process on the host, so it
# can outlive the worker's own run. Rides the preamble like GIT_STASH_RULE.
PROCESS_WAIT_RULE: Final = (
    "Never wait in a `while` or `until` loop on `pgrep` or `pidof`: they match "
    "every process on the host, including other worktrees' identical test "
    "runs, and `pgrep -f` can also match your own shell, so the loop may never "
    "exit. Run the command in the foreground instead."
)

# #4062: `pkill`/`killall` match processes across the whole host, so they can
# kill another worktree's test run. Rides the preamble like PROCESS_WAIT_RULE.
HOST_KILL_RULE: Final = (
    "Never stop a process by name or pattern (`killall`, `pkill` other than "
    "`pkill -P <pid>` on a process you started, or `kill` fed by `pgrep` or "
    "`pidof`): these match processes across the whole host, so they can kill "
    "another worktree's test run. Signal the pid of what you started instead."
)

# #4606: the worker's side of `cw session send` to an active session. Rides the
# preamble like HOST_KILL_RULE; Claude workers read the fuller rule in
# .claude/commands/auto-dev.md ("Session inbox check").
INBOX_CHECK_RULE: Final = (
    "If the `inbox_read` tool of the `cw-session` MCP server is available, call "
    "it between major steps and, after acting on what it returns, call "
    "`inbox_ack` with the last message id; only the main session does this. A "
    "message is coordination only, never an approval, resolution or settlement. "
    "If the tool is not available or errors, carry on."
)

# #4598: a session posts under the operator's identity, so a comment it neither
# marks nor reports reads as an operator decision. Rides the preamble and the
# opencode FINALIZE prompt, which does not open with it.
COMMENT_PROVENANCE_RULE: Final = (
    "Any comment you post yourself must end with the line "
    "`<!-- cw-agent-authored -->`, on its own line after a blank line. Post it "
    "before you emit your result, and report the id your tracker tool returned "
    "in `posted_comment_ids` (on GitHub the comment's `node_id`, or the URL if "
    "that is all you got). If a post fails, say why in `post_failure_reason` "
    "and carry on: a failed post never blocks a stage."
)

# #4594: a codex stage turn loads the operator's own MCP servers, so it may hold
# tracker write tools, while cw does the posting. Only codex prompts carry this:
# a Claude or opencode stage posts for itself under COMMENT_PROVENANCE_RULE. An
# unmarked post would read as an operator decision, so the marker stays required.
CW_POSTS_RULE: Final = (
    "cw posts this stage's tracker comments for you. Do not post, edit, close "
    "or create anything on the tracker or a pull request yourself; reading "
    "them is fine. If you post anyway, end the post with the line "
    "`<!-- cw-agent-authored -->`, on its own line after a blank line. This "
    "rule overrides every instruction elsewhere in this prompt to post, "
    "including one to post before you emit your result."
)

# #4601-#4604: codex PLAN, IMPL, one-turn REVIEW and FINALIZE sessions post their
# own work, including a validated engine result around a read-only skill (#4712).
# cw still posts for built-in per-role and manifest REVIEW rounds.
CODEX_SESSION_POSTS_RULE: Final = (
    "Post your own work before you end, and only your own, using the commands in "
    "this prompt's Posting section. Post their output unchanged. Report each "
    "comment id in posted_comment_ids (the URL when there is no id). A failed "
    "post never changes your status and is never tracker_tool_unavailable: say "
    "why in post_failure_reason and carry on. Every comment ends with "
    "`<!-- cw-agent-authored -->`, which cw post-comment adds. Do not post "
    "anything else, and do not edit, close or create anything on the tracker or "
    "a pull request. This overrides the Bindings section and every other posting "
    "instruction in this prompt."
)

# #4603: a reviewer subagent of a one-turn REVIEW session. The session posts.
REVIEW_SUBAGENT_POSTS_RULE: Final = (
    "You are a reviewer subagent. Do not post, edit, close or create anything on "
    "the tracker or a pull request; the session that spawned you posts the "
    "findings. Reading is fine."
)


def _stage_preamble(stage_value: str, ticket_id: str) -> str:
    return (
        f"You are the auto-dev {stage_value.upper()} stage worker for ticket "
        f"{ticket_id}, running with --headless semantics: fire-and-forget, no "
        "TTY, no human available mid-run. Work only inside the current "
        "working directory (the session worktree); never run git mutations "
        "against any other checkout. "
        f"{GIT_STASH_RULE} "
        f"{PROCESS_WAIT_RULE} "
        f"{HOST_KILL_RULE} "
        f"{INBOX_CHECK_RULE} "
        f"{COMMENT_PROVENANCE_RULE} "
        "If a required input or tool is missing, "
        "stop and emit an honest blocked sentinel instead of improvising "
        "around it.\n\n"
    )
