"""The prompt and role files of a one-turn codex review round (#4603).

The session is told to spawn one reviewer subagent per role file, so the prompt
itself stays short: each role's full prompt (agent specification, diff, settled
findings) is a file under :data:`ROLE_PROMPT_DIR`. Those files and
:data:`FINDINGS_PATH` are inputs and output of one turn. cw never decides from
them, so the read-only guard does not list them as authoritative.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Final

from cw.codex_post_commands import post_commands
from cw.contract_manifest import TICKET_SNAPSHOT_STEP
from cw.review_engine.constants import role_slug
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE

if TYPE_CHECKING:
    from collections.abc import Mapping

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


def _ticket_step(ticket_id: str, client_name: str) -> str:
    snapshot = TICKET_SNAPSHOT_STEP.replace("<ticket>", ticket_id).replace(
        "<client>", client_name
    )
    return (
        "## Ticket\n\n"
        "Read the ticket body and comments yourself, with exactly the read that the "
        '"Bindings" section at the end of this prompt names. '
        f"Then {snapshot}Only what that report marks binding binds; every other "
        "comment is context.\n\n"
        "If you cannot read the ticket, spawn no reviewer and post nothing: answer "
        "with an empty `documents` list and a `ticket_read_error` that names the tool "
        "that failed and its error. Where the Bindings section says to emit a blocked "
        "status for a read, do this instead."
    )


def _reviewers_step(role_files: Mapping[str, str]) -> str:
    lines = "\n".join(f"- {role}: {path}" for role, path in role_files.items())
    return (
        "## Reviewers\n\n"
        "Spawn one reviewer subagent for each line below, all of them. Each line is "
        "the reviewer's name and the file with its instructions:\n\n"
        f"{lines}\n\n"
        "Tell each subagent to read its whole file, in parts if a tool truncates it, "
        "and to follow it. One that cannot read all of its file says so with status "
        "`degraded`, or `failed` when it could not read the file at all. Also give it "
        "the ticket title, the ticket body and the binding resolutions, and nothing "
        "else.\n\n"
        "Put each document a subagent returns into `documents` unchanged, with "
        "`reviewer_role` exactly the name on its line. Never add, drop, merge or "
        "re-grade a finding. For a reviewer that returned nothing, add a document with "
        "status `failed`, no findings and the reason as its `detail`."
    )


def _posting_step(
    ticket_id: str,
    client_name: str,
    reviewed_sha: str,
    *,
    github: bool,
    shard: str,
    reviewer_label: str,
) -> str:
    return (
        "## Posting\n\n"
        "When every reviewer has returned, post one comment, also when there are no "
        "findings. Write its text to the temporary file below, never to a file in the "
        "worktree:\n\n"
        '```bash\nbody="$(mktemp)"\n```\n\n'
        "It starts with these lines:\n\n"
        f"```\n## {reviewer_label} reviewer findings\n\n"
        "Reviewer findings before cw's ledger; not this round's verdict.\n\n"
        f"Reviewed commit: {reviewed_sha}{shard}\n```\n\n"
        "Then, for each reviewer, its status and its findings: severity, file:line, "
        "summary and consequence.\n\n"
        f"{CODEX_SESSION_POSTS_RULE}\n\n"
        f"{post_commands(ticket_id, client_name, github=github)}"
    )


def render_session_prompt(
    *,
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
    return "\n\n".join(
        [
            f"You run one code review round of ticket `{ticket_id}`. Reviewer "
            "subagents review; you do not. Change no file in the worktree.",
            f"reviewed_sha: {reviewed_sha}",
            _ticket_step(ticket_id, client_name),
            _reviewers_step(role_files),
            _posting_step(
                ticket_id,
                client_name,
                reviewed_sha,
                github=github,
                shard=label,
                reviewer_label=reviewer_label,
            ),
            "## Answer\n\n"
            "Answer with one JSON object of the provided schema: `reviewed_sha` "
            "exactly as given above, `documents`, `ticket_read_error` (null when you "
            "read the ticket), `posted_comment_ids` and `post_failure_reason`.",
            bindings_block,
        ]
    )
