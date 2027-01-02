"""The prompt and role files of a one-session review round (#4603).

The session is told to spawn one reviewer subagent per role file, so the prompt
itself stays short: each role's full prompt (agent specification, diff, settled
findings) is a file under :data:`ROLE_PROMPT_DIR`. Those files and
:data:`FINDINGS_PATH` are inputs and output of one turn. cw never decides from
them, so the read-only guard does not list them as authoritative.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Final

from cw.codex_post_commands import post_commands
from cw.contract_manifest import TICKET_SNAPSHOT_STEP
from cw.review_engine.constants import role_slug
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cw.stage_skill import ReviewSkill

ROLE_PROMPT_DIR: Final = Path(".cw") / "review-roles"
FINDINGS_PATH: Final = Path(".cw") / "review-findings.json"


def write_role_prompts(
    worktree: Path, prompts_by_role: Mapping[str, str]
) -> dict[str, str]:
    """Write one file per role; return each role's worktree-relative POSIX path.

    The directory is replaced, so a role of an earlier turn leaves no file. An
    ``OSError`` propagates: a round without its prompts cannot run.
    """
    directory = worktree / ROLE_PROMPT_DIR
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    paths: dict[str, str] = {}
    for role, prompt in prompts_by_role.items():
        relative = ROLE_PROMPT_DIR / f"{role_slug(role)}.md"
        (worktree / relative).write_text(prompt, encoding="utf-8")
        paths[role] = relative.as_posix()
    return paths


def render_session_prompt(
    *,
    skill: ReviewSkill,
    ticket_id: str,
    client_name: str,
    reviewed_sha: str,
    role_files: Mapping[str, str],
    github: bool,
    bindings_block: str,
    shard: int,
    shard_count: int,
    reviewer_label: str,
) -> str:
    """The stdin prompt of one review turn; *shard* is 1-based.

    An unsharded round passes 1 and 1, and its comment names no shard.
    *reviewer_label* (``Codex``, ``Claude``) titles the findings comment.
    """
    label = f", shard {shard}/{shard_count}" if shard_count > 1 else ""
    names = {"<ticket>": ticket_id, "<client>": client_name}
    snapshot = re.sub(r"<ticket>|<client>", lambda m: names[m[0]], TICKET_SNAPSHOT_STEP)
    return skill.bind(
        ticket_id=ticket_id,
        client_name=client_name,
        reviewed_sha=reviewed_sha,
        snapshot=snapshot,
        role_files="\n".join(f"- {role}: {path}" for role, path in role_files.items()),
        reviewer_label=reviewer_label,
        shard=label,
        posts_rule=CODEX_SESSION_POSTS_RULE,
        post_commands=post_commands(ticket_id, client_name, github=github),
        bindings=bindings_block,
    )
