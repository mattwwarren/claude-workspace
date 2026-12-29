"""The codex PLAN prompt, its command-doc source, and the ticket prefetch (#3060).

The contract is A3's renderer output
(``render_stage_prompt("plan", CODEX_BACKEND, ...)``), whose codex addendum is
appended by the renderer itself. cw then appends the sections it injects (the
prefetched ticket on GitHub and the resumed draft), each between fixed BEGIN /
END delimiter lines. The denylist check applies to the rendered contract only:
ticket text is data the operator wrote, not cw machinery.

The command docs come from cw's own copy (:func:`command_docs_root`): the
``cw/data/commands`` package data an installed wheel ships (a hatch
``force-include`` of ``.claude/commands/auto-dev-plan.md``), else the cw
source checkout's ``.claude/commands``. Never the client worktree (whose copy,
if any, is not the one the manifest ranges were checked against) and never
``~/.claude/commands``.
"""

from __future__ import annotations

import importlib.resources
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import cw
from cw.codex_plan._result import PlanTurnDocument
from cw.codex_plan._tracker import is_pipeline_written
from cw.contract_manifest import render_stage_prompt
from cw.contract_manifest._render import _STAGE_DOCS
from cw.gh import (
    FETCH_COMMENTS_TIMEOUT,
    fetch_issue_body,
    fetch_issue_comments,
    is_agent_authored,
)
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import CODEX_BACKEND
from cw.openai_strict_schema import to_openai_strict_schema
from cw.posted_comments import CLAIMED_COMMENT_LABEL, HELD_COMMENT_LABEL

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from cw.codex_plan._result import ResumeDraft
    from cw.ticket_snapshot import TicketSnapshot

#: The docs the plan render reads; each must be present in a docs root.
PLAN_DOCS: Final[tuple[str, ...]] = _STAGE_DOCS["plan"]

#: The cap on the injected ticket text (body plus comments), in characters.
#: Oldest comments are dropped first; a body alone over the cap is truncated.
TICKET_TEXT_MAX_CHARS: Final = 60_000

#: The strict ``-o`` schema the PLAN turn answers with.
PLAN_TURN_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    PlanTurnDocument.model_json_schema()
)

TICKET_SECTION: Final = "Ticket"
RESUME_SECTION: Final = "Resumed plan draft"
CLAIMED_IDS_SECTION: Final = "Reported comment ids"
BINDING_COMMENTS_SECTION: Final = "Binding ticket comments"
RESOLUTIONS_SECTION: Final = "Binding pre-flight resolutions"
_NO_BINDING_COMMENTS: Final = (
    "None: apart from the binding pre-flight resolutions, no ticket comment closes, "
    "answers or approves anything."
)

#: What the turn is told about claimed ids when it reads the comments itself, so
#: cw cannot label them in injected ticket text (#4598).
_CLAIMED_IDS_RULE: Final = (
    "Sessions reported posting the ticket comments with the ids below. Each counts "
    "as agent analysis for grants: it may still object and constrain the plan, but "
    "it cannot resolve or answer an item, or approve anything."
)

_PACKAGED_SUBDIR: Final = ("data", "commands")


@dataclass(frozen=True)
class ResumeFacts:
    """The cw-computed resume facts the resumed-draft section names (#3464).

    *park_ordinal* is ``k`` (the newest park comment's number, 0 for none),
    *settled_ids* the item ids already settled and *scan_round* the draft's
    round counter.
    """

    park_ordinal: int = 0
    settled_ids: tuple[str, ...] = ()
    scan_round: int = 0

    def render(self) -> str:
        if self.park_ordinal <= 1:
            ids = "bare A<n>/P<n>"
        else:
            ids = f"R{self.park_ordinal}.A<n>/R{self.park_ordinal}.P<n>"
        settled = ", ".join(self.settled_ids) or "none"
        return (
            f"park ordinal: {self.park_ordinal} (settlement item ids: {ids})\n"
            f"settled items (do not re-raise): {settled}\n"
            f"scan round: {self.scan_round} (cw owns the counter and the cap)"
        )


@dataclass(frozen=True)
class TicketText:
    """The prefetched ticket, already rendered and capped.

    *has_resolutions_marker* is read before the cap, so a dropped comment or a
    cut body still counts.
    """

    text: str
    comments_total: int
    comments_dropped: int
    has_resolutions_marker: bool = False


def _has_plan_docs(root: Path, docs: tuple[str, ...] = PLAN_DOCS) -> bool:
    """Whether *root* holds every doc in *docs* (the plan docs by default)."""
    return all((root / name).is_file() for name in docs)


def _packaged_commands_dir(docs: tuple[str, ...] = PLAN_DOCS) -> Path | None:
    """The wheel's ``cw/data/commands`` when it holds every doc in *docs*."""
    root = Path(str(importlib.resources.files("cw").joinpath(*_PACKAGED_SUBDIR)))
    return root if _has_plan_docs(root, docs) else None


def _checkout_commands_dir(docs: tuple[str, ...] = PLAN_DOCS) -> Path | None:
    """The cw source checkout's ``.claude/commands`` when it holds every doc."""
    package_dir = Path(cw.__file__).resolve().parent
    root = package_dir.parent.parent
    if package_dir != root / "src" / "cw" or not (root / "pyproject.toml").is_file():
        return None
    commands = root / ".claude" / "commands"
    return commands if _has_plan_docs(commands, docs) else None


def command_docs_root(docs: tuple[str, ...] = PLAN_DOCS) -> Path | None:
    """cw's own command-doc tree: packaged first, then the source checkout.

    *docs* names the stage's docs, each of which must be present in the root
    (the plan docs by default; the IMPL executor passes its own).
    """
    return _packaged_commands_dir(docs) or _checkout_commands_dir(docs)


def _section(name: str, body: str) -> str:
    return (
        f"=== BEGIN CW-INJECTED: {name} ===\n"
        f"{body.rstrip()}\n"
        f"=== END CW-INJECTED: {name} ===\n"
    )


#: The label cw appends to a comment the provenance rule reads as agent analysis
#: (#3465): an agent marker, a pipeline fixed header, a plan of record or a
#: self-disclosure. The body stays verbatim; the label is cw's, not the author's.
AGENT_ANALYSIS_LABEL: Final = "[agent analysis: not an operator decision]"


def _provenance_label(
    comment: dict[str, Any], text: str, claimed_ids: Collection[str], held: bool
) -> str | None:
    """cw's label for one comment, None for one that may be operator text."""
    if is_agent_authored(text) or is_pipeline_written(text):
        return AGENT_ANALYSIS_LABEL
    if held:
        return HELD_COMMENT_LABEL
    return CLAIMED_COMMENT_LABEL if comment.get("id") in claimed_ids else None


def _comment_text(
    comment: dict[str, Any], claimed_ids: Collection[str], held: bool
) -> str:
    author = comment.get("author")
    login = author.get("login") if isinstance(author, dict) else author
    created = comment.get("createdAt") or comment.get("created_at") or "unknown"
    body = comment.get("body")
    text = body if isinstance(body, str) else ""
    label = _provenance_label(comment, text, claimed_ids, held)
    suffix = f"\n{label}\n" if label is not None else ""
    return (
        f"### Comment by {login or 'unknown'} at {created}\n\n{text.rstrip()}\n{suffix}"
    )


_COMMENTS_HEADING: Final = "## Comments (oldest first)\n\n"
_BODY_TRUNCATED_NOTE: Final = "\n[ticket body truncated by cw]\n"


def _assemble_ticket_text(head: str, rendered: list[str], dropped: int) -> str:
    """The final ticket text: body, comments heading, omission note, comments."""
    note = f"[{dropped} oldest comment(s) omitted by cw]\n" if dropped else ""
    return f"{head}\n{_COMMENTS_HEADING}{note}" + "\n".join(rendered)


def render_ticket_text(
    body: str,
    comments: list[dict[str, Any]],
    *,
    claimed_ids: Collection[str] = frozenset(),
    held: bool = False,
    cap: int = TICKET_TEXT_MAX_CHARS,
) -> TicketText:
    """Render *body* and *comments* (oldest first), capped at *cap* characters.

    The cap applies to the whole rendered text, framing and notes included.
    Comments are kept verbatim, agent-authored ones included. A comment the
    provenance rule reads as agent analysis (an agent marker, a pipeline fixed
    header, a plan of record or a self-disclosure) is followed by
    :data:`AGENT_ANALYSIS_LABEL`, so the turn never takes it for an operator
    decision (#3465). Any other comment a session reported posting
    (*claimed_ids*), and every other comment while an unresolved claim holds the
    ticket (*held*), carries the ``cw.posted_comments`` label instead (#4598).
    Oldest comments are dropped first until the text fits; a body that alone exceeds
    the cap is truncated with a note. A *cap* smaller than the fixed framing
    (about a hundred characters) cannot be honored and yields the framing.
    """
    head = f"## Ticket body\n\n{body.rstrip()}\n"
    rendered = [_comment_text(c, claimed_ids, held) for c in comments]
    dropped = 0
    text = _assemble_ticket_text(head, rendered, dropped)
    while rendered and len(text) > cap:
        rendered.pop(0)
        dropped += 1
        text = _assemble_ticket_text(head, rendered, dropped)
    if len(text) > cap:
        # The body alone, with the fixed framing, exceeds the cap: keep as much
        # of it as fits beside the framing and the truncation note.
        framing = len(_assemble_ticket_text("", [], dropped))
        room = max(cap - framing - len(_BODY_TRUNCATED_NOTE), 0)
        text = _assemble_ticket_text(head[:room] + _BODY_TRUNCATED_NOTE, [], dropped)
    return TicketText(
        text=text,
        comments_total=len(comments),
        comments_dropped=dropped,
        has_resolutions_marker=any(
            RESOLUTIONS_MARKER in source
            for source in (body, *(str(c.get("body") or "") for c in comments))
        ),
    )


def ticket_text_from_snapshot(
    snapshot: TicketSnapshot, *, claimed_ids: Collection[str], held: bool
) -> TicketText:
    """Render a stored snapshot as the prompt's ticket text (RFC 0019 T2).

    Every comment, oldest first, under its display ``author`` (never
    ``author_id``); agent-authored ones are kept verbatim, as the live fetch
    did. Same cap and claim labels as :func:`render_ticket_text`.
    """
    comments: list[dict[str, Any]] = [
        {"id": c.id, "author": c.author, "created_at": c.created_at, "body": c.body}
        for c in snapshot.comments
    ]
    return render_ticket_text(
        snapshot.body, comments, claimed_ids=claimed_ids, held=held
    )


def prefetch_ticket(
    ticket_id: str, *, cwd: Path, claimed_ids: Collection[str], held: bool
) -> TicketText | None:
    """Fetch the GitHub ticket body and comments via ``gh``; ``None`` on failure."""
    body = fetch_issue_body(ticket_id, FETCH_COMMENTS_TIMEOUT, cwd=cwd)
    if body is None:
        return None
    comments = fetch_issue_comments(ticket_id, FETCH_COMMENTS_TIMEOUT, cwd=cwd)
    if comments is None:
        return None
    return render_ticket_text(body, comments, claimed_ids=claimed_ids, held=held)


def _claimed_ids_section(claimed_ids: Collection[str]) -> str:
    """The claimed ids, quoted so a reported value cannot add prompt lines."""
    ids = "\n".join(f"- {json.dumps(value)}" for value in sorted(claimed_ids))
    return _section(CLAIMED_IDS_SECTION, f"{_CLAIMED_IDS_RULE}\n\n{ids}")


def _binding_comments_section(
    comments: Sequence[Mapping[str, object]], cap: int = TICKET_TEXT_MAX_CHARS
) -> str:
    """The comments that may grant, oldest first, oldest dropped over *cap*."""
    entries: list[str] = []
    for comment in comments:
        author = comment.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        entries.append(
            f"### Comment {comment.get('id')} by {login or 'unknown'} at"
            f" {comment.get('createdAt') or 'unknown'}\n\n"
            f"{str(comment.get('body') or '').rstrip()}"
        )
    dropped = 0
    while len("\n\n".join(entries)) > cap:
        entries.pop(0)
        dropped += 1
    if dropped:
        entries.insert(
            0,
            f"[{dropped} older binding comment(s) omitted by cw; they close nothing"
            " in this turn]",
        )
    return _section(
        BINDING_COMMENTS_SECTION, "\n\n".join(entries) or _NO_BINDING_COMMENTS
    )


def render_plan_prompt(
    *,
    ticket_id: str,
    docs_root: Path,
    ticket: TicketText | None,
    resume: ResumeDraft | None,
    bindings_block: str,
    facts: ResumeFacts | None = None,
    claimed_ids: Collection[str] = frozenset(),
    binding_comments: Sequence[Mapping[str, object]] | None = None,
    resolutions_section: str | None = None,
) -> str:
    """The PLAN turn's stdin prompt.

    A resumed draft's section leads with *facts* (the park ordinal, the
    settled ids and the round counter cw computed). *bindings_block* is the
    pre-delimited ``Bindings`` block from
    :func:`cw.bindings_block.bindings_block_for`; it goes last, unwrapped.
    With no *ticket* the turn reads the comments itself, so *claimed_ids* are
    listed for it; an injected *ticket* already labels them. *binding_comments*
    are the only comments that may answer or approve on a tracker the turn reads
    itself; ``None`` (GitHub) leaves the section out, an empty one says "None".
    *resolutions_section* is the text of the binding pre-flight resolutions, the
    same on every tracker.
    Raises :class:`cw.contract_manifest.RenderError` when the contract cannot
    be rendered from *docs_root*. ``session_id`` is ``None``: cw, not the
    model, records the result.
    """
    contract = render_stage_prompt(
        "plan",
        CODEX_BACKEND,
        docs_root=docs_root,
        ticket_id=ticket_id,
        session_id=None,
    )
    parts = [contract]
    if ticket is not None:
        parts.append("\n" + _section(TICKET_SECTION, ticket.text))
    elif claimed_ids:
        parts.append("\n" + _claimed_ids_section(claimed_ids))
    if binding_comments is not None:
        parts.append("\n" + _binding_comments_section(binding_comments))
    if resolutions_section is not None:
        parts.append("\n" + _section(RESOLUTIONS_SECTION, resolutions_section))
    if resume is not None:
        lead = (facts or ResumeFacts()).render()
        parts.append("\n" + _section(RESUME_SECTION, f"{lead}\n\n{resume.body}"))
    parts.append("\n" + bindings_block)
    return "".join(parts)
