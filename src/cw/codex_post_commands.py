"""The posting commands a codex stage prompt gives its session (#4601, #4602).

The codex PLAN and IMPL sessions post their own ticket comment, so their prompts
carry the same commands: post the file ``$body``, then record the comment's id.
:mod:`cw.codex_stage_post` is the opposite job, a comment cw posts itself.
"""

from __future__ import annotations


def post_commands(
    ticket_id: str, client_name: str, *, github: bool, options: str = ""
) -> str:
    """The commands that post the file ``$body``, then record the comment's id.

    *github* is the run's resolved read target, not the tracker's label: a
    target read through MCP is never offered the command that posts to GitHub.
    """
    post = f'cw post-comment {ticket_id} -c {client_name}{options} --body-file "$body"'
    snapshot = f"cw ticket snapshot {ticket_id} -c {client_name} --json"
    emit = (
        f'```bash\nout="$(mktemp -d)"\n{post} --emit-only --out-dir "$out"\n```\n\n'
        "then post each `out_files` entry unchanged, in order, with your tracker's "
        "create-comment tool.\n\n"
    )
    direct = (
        "When the tracker is GitHub, or unset:\n\n"
        f"```bash\n{post}\n```\n\n"
        "Each entry of `posted` in its output has the comment's `id`.\n\n"
        "On any other tracker:\n\n"
    )
    return (
        f"{direct if github else ''}{emit}"
        "Then record what you posted, with one `--posted-id` per comment:\n\n"
        f"```bash\n{snapshot} --posted-id <id>\n```\n\n"
        "On a tracker other than GitHub, and on an unset one (the command then asks "
        "for it), fetch the ticket and its comments again, add `--from-json -` and "
        "pass the ticket document on stdin."
    )


__all__ = ["post_commands"]
