"""Worktree-isolation rule for the Claude worker prompts (#3957, #4595).

Leaf module with no ``cw`` imports, like ``gate_job_rule``: the claude-native
stage prompt, the fix prompt and the address-review prompt all carry
:data:`WORKTREE_ISOLATION_RULE`. Claude Code tells a background session to call
``EnterWorktree`` before editing, and exempts only ``.claude/worktrees/``, which
cw's ``~/.cw/wt/`` worktrees are not under. The rule answers that instruction;
cw does not deny the tool.
"""

from typing import Final

WORKTREE_ISOLATION_RULE: Final[str] = (
    "You are already isolated: cw started this session inside its own git "
    "worktree, your current working directory. The background-session "
    "instruction to call `EnterWorktree` before editing does not apply here, "
    "even though the directory is not under `.claude/worktrees/`. Do not call "
    "`EnterWorktree`; edit, commit and push in this directory."
)
