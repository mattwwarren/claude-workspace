"""The codex FINALIZE prompt and its injected sections (#3062, RFC 0018 C3).

The contract is A3's renderer output
(``render_stage_prompt("finalize", CODEX_BACKEND, ...)``), whose codex
addendum (``_FINALIZE_CODEX_ADDENDUM``) is appended by the renderer itself and
states which steps cw owns. cw then appends the sections it injects, each
between fixed BEGIN / END delimiter lines (the ``_section`` helper PLAN
shares, with IMPL's fence escape): the pull request cw created, the approved
plan, cw's branch facts, the operator override JSON (only when overridden), the
deferred review findings, the comment ids sessions reported posting and the files
the turn writes. The posting commands and the Bindings block go last. The turn
reads the ticket itself (#4604), so no ticket text is injected.

An absent, unreadable or whitespace-only artifact omits its whole section (no
heading, no placeholder): ``.cw/deferred-findings.md`` exists on a codex lane
only when the review recorded SHOULD_FIX deferrals, and the finalize doc says
to omit the section when it is absent or empty.

The command docs come from cw's own copy via
:func:`cw.codex_plan._prompt.command_docs_root` called with
:data:`FINALIZE_DOCS`. ``ship-it.md`` is never packaged; the renderer
appends its ``_SHIP_IT_FALLBACK`` instead.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from cw.codex_impl._prompt import _escape_injected_fences
from cw.codex_plan._prompt import _claimed_ids_section, _section
from cw.codex_plan._result import PLAN_MD_RELATIVE_PATH
from cw.codex_post_commands import post_commands
from cw.contract_manifest import render_stage_prompt
from cw.contract_manifest._render import _STAGE_DOCS
from cw.models import CODEX_BACKEND
from cw.openai_strict_schema import to_openai_strict_schema
from cw.review_adjudication import DEFERRED_FINDINGS_RELATIVE_PATH
from cw.stage_verification.finalize_result import FinalizeTurnDocument

if TYPE_CHECKING:
    from collections.abc import Collection

#: The docs the finalize render reads; each must be present in a docs root.
FINALIZE_DOCS: Final[tuple[str, ...]] = _STAGE_DOCS["finalize"]

#: The strict ``-o`` schema the FINALIZE turn answers with.
FINALIZE_TURN_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    FinalizeTurnDocument.model_json_schema()
)

PR_SECTION: Final = "Pull request"
PLAN_SECTION: Final = "Approved plan"
BRANCH_SECTION: Final = "Branch facts"
OVERRIDE_SECTION: Final = "Operator override (JSON)"
DEFERRED_SECTION: Final = "Deferred review findings"
FILES_SECTION: Final = "Description files"

#: The artifacts' owners define their paths (#3550).
PLAN_RELATIVE: Final = PLAN_MD_RELATIVE_PATH
DEFERRED_RELATIVE: Final = DEFERRED_FINDINGS_RELATIVE_PATH

#: The files the turn hands its text over in (#4604); cw deletes them before the
#: turn, so what it reads afterwards is this turn's.
TITLE_RELATIVE: Final = Path(".cw/finalize-pr-title.txt")
BODY_RELATIVE: Final = Path(".cw/finalize-pr-body.md")
OVERRIDE_RELATIVE: Final = Path(".cw/finalize-override.md")

#: The ``.cw/`` writes the read-only guard allows the FINALIZE turn.
FINALIZE_AUTHORED_PATHS: Final = frozenset(
    path.as_posix() for path in (TITLE_RELATIVE, BODY_RELATIVE, OVERRIDE_RELATIVE)
)

_FILES_BODY: Final = (
    f"{TITLE_RELATIVE.as_posix()}: the pull request title, one line\n"
    f"{BODY_RELATIVE.as_posix()}: the pull request description, in Markdown\n"
    f"{OVERRIDE_RELATIVE.as_posix()}: the Operator override section, only when an "
    "operator override is injected above"
)


def read_artifact(worktree: Path, relative: Path) -> str | None:
    """The artifact's text, or ``None`` when absent, unreadable or blank."""
    try:
        text = (worktree / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if text.strip() else None


def render_finalize_posting(
    *,
    ticket_id: str,
    client_name: str,
    pr_url: str,
    github: bool,
    releases: list[str],
    skip: Literal["free_text", "already_posted"] | None,
) -> str:
    """How the turn posts its one comment, the PR link; cw posts none (#4604).

    *skip* is why there is nothing to post. *releases* are the review gates a
    recipe released, for the same comment. *github* picks the commands.
    """
    if skip is not None:
        why = (
            "Post nothing: the link to this pull request is already on the ticket."
            if skip == "already_posted"
            else "This ticket is free text: there is no ticket to read and nothing "
            "to post."
        )
        return (
            f"## Posting\n\n{why} Return an empty posted_comment_ids and a null "
            "post_failure_reason.\n"
        )
    named = (
        "A gate recipe approved this ticket's review with no person present. Put "
        "these lines in the same comment, unchanged, under a line that says so:\n\n"
        + "\n".join(releases)
        + "\n\n"
        if releases
        else ""
    )
    return (
        "## Posting\n\n"
        "Post one comment for this run, after your files are written, and only when "
        "your status is stage_complete. Post nothing when you report a blocker. "
        "Write its text to the temporary file below, never to a file in the "
        "worktree:\n\n"
        '```bash\nbody="$(mktemp)"\n```\n\n'
        f"The comment's first line is `PR: {pr_url}`.\n\n"
        f"{named}"
        f"{post_commands(ticket_id, client_name, github=github)}\n"
    )


def render_finalize_prompt(
    *,
    ticket_id: str,
    docs_root: Path,
    worktree: Path,
    pr_url: str,
    branch_facts: str,
    override_json: str | None,
    claimed_ids: Collection[str],
    posting: str,
    bindings_block: str,
) -> str:
    """The FINALIZE turn's stdin prompt.

    Raises :class:`cw.contract_manifest.RenderError` when the contract cannot
    be rendered from *docs_root*. ``session_id`` is ``None``: cw, not the
    model, records the result. *override_json* is set only when the must-fix
    override check reported ``overridden``. The turn reads the ticket itself, so
    *claimed_ids* (the comments sessions reported posting) are listed for it.
    *posting* is :func:`render_finalize_posting`'s text.
    """
    contract = render_stage_prompt(
        "finalize",
        CODEX_BACKEND,
        docs_root=docs_root,
        ticket_id=ticket_id,
        session_id=None,
    )
    sections = [
        (PR_SECTION, pr_url),
        (PLAN_SECTION, read_artifact(worktree, PLAN_RELATIVE)),
        (BRANCH_SECTION, branch_facts if branch_facts.strip() else None),
        (OVERRIDE_SECTION, override_json),
        (DEFERRED_SECTION, read_artifact(worktree, DEFERRED_RELATIVE)),
    ]
    parts = [contract]
    parts.extend(
        "\n" + _section(name, _escape_injected_fences(body))
        for name, body in sections
        if body is not None
    )
    if claimed_ids:
        parts.append("\n" + _claimed_ids_section(claimed_ids))
    parts.append("\n" + _section(FILES_SECTION, _FILES_BODY))
    parts.append("\n" + posting)
    parts.append("\n" + bindings_block)
    return "".join(parts)
