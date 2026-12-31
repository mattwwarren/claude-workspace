"""The one bindings-block renderer (RFC 0019 R2, #3703).

Every harness gets the same text: a delimited ``Bindings`` block that tells the
agent how to read and post on the client's tracker and which system plays each
other role. The block is written into ``cw-context.json`` (``bindings_block``)
at spawn and inlined into the codex and opencode stage prompts, so the context
key and the prompt carry the same bytes.

Output is deterministic: roles render in :class:`Role` order, operations in
:class:`TicketOp` order, and there are no timestamps. The BEGIN/END lines make
"exactly one block" a plain count.

A leaf module. It imports the bindings model, the stage enum, the tracker
constants and the blocker vocabulary, so ``opencode_runner``, ``spawn`` and the
codex prompt builders can import it without an import cycle. ``ClientConfig``
appears only in a ``TYPE_CHECKING`` import.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    PLAN_MISSING_CONTEXT_BLOCKER_REASON,
    TRACKER_TOOL_UNAVAILABLE_BLOCKER_REASON,
)
from cw.models.bindings import (
    Bindings,
    Harness,
    McpRealization,
    Role,
    RoleBinding,
    TicketOp,
    TicketsBinding,
)
from cw.models.enums import Stage
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker

if TYPE_CHECKING:
    from cw.models.client import ClientConfig

BINDINGS_SECTION: Final = "Bindings"
BINDINGS_BEGIN: Final = f"=== BEGIN CW-INJECTED: {BINDINGS_SECTION} ==="
BINDINGS_END: Final = f"=== END CW-INJECTED: {BINDINGS_SECTION} ==="

#: The one line both opencode REVIEW prompts and the codex REVIEW path carry.
REVIEW_NO_TRACKER_LINE: Final = "This stage performs no tracker operations."

#: The ``(harness, stage)`` turns that read and post an unset tracker's ticket on
#: GitHub (REVIEW: the one-session round, codex #4603 and Claude #4702).
#: Everywhere else an unset tracker is told to block.
_UNSET_READS_GH: Final = frozenset(
    {
        (Harness.CODEX, Stage.PLAN),
        (Harness.CODEX, Stage.IMPL),
        (Harness.CODEX, Stage.REVIEW),
        (Harness.CODEX, Stage.FINALIZE),
        (Harness.CLAUDE_NATIVE, Stage.REVIEW),
    }
)

_PLACEHOLDER_ID: Final = "<ticket-id>"
_SAFE_RE: Final = re.compile(r"[A-Za-z0-9_.@-]+")

_FAILURE_PARAGRAPH: Final = (
    "If no tool for this tracker is available in this session, or a call "
    "fails, do not improvise or skip: emit status blocked with blocker.reason "
    f"`{TRACKER_TOOL_UNAVAILABLE_BLOCKER_REASON}` (for a write) or "
    f"`{PLAN_MISSING_CONTEXT_BLOCKER_REASON}` "
    "(for a read), with blocker.details naming the tracker, the operation and "
    "the error."
)

_UNSET_LINE: Final = (
    f"Tracker unknown: emit blocked `{TRACKER_TOOL_UNAVAILABLE_BLOCKER_REASON}`."
)

_OP_PHRASES: Final[dict[TicketOp, str]] = {
    TicketOp.GET: "the get-issue operation",
    TicketOp.LIST_COMMENTS: "the list-comments operation",
    TicketOp.COMMENT: "the create-comment operation",
    TicketOp.CLOSE: "the close operation",
    TicketOp.CREATE: "the create operation",
}

#: Operations listed whether or not the binding names a tool for them.
_ALWAYS_OPS: Final = (TicketOp.GET, TicketOp.LIST_COMMENTS, TicketOp.COMMENT)


def _quote(value: str) -> str:
    """Pass a safe name through; JSON-quote anything else.

    A newline or a fake END line in an operator string cannot break the
    one-block invariant once quoted, and ordinary names stay byte-identical.
    """
    return value if _SAFE_RE.fullmatch(value) else json.dumps(value)


def _join(items: list[str]) -> str:
    """Join with an Oxford comma; the generic phrase list is never empty."""
    *head, last = items
    if not head:
        return last
    if len(head) == 1:
        return f"{head[0]} and {last}"
    return ", ".join(head) + ", and " + last


def _github_line(ticket_id: str) -> str:
    return (
        f"Tracker: {TRACKER_GITHUB_ISSUES}. Read: `gh issue view {ticket_id} "
        "--json title,body,comments`. Post: `gh issue comment "
        f"{ticket_id} --body-file <file>`."
    )


def _unset_gh_line(ticket_id: str) -> str:
    """An unset tracker, for a stage that reads and posts it on GitHub."""
    return (
        "Tracker: unset, so cw reads and posts this ticket on GitHub. Read: "
        f"`gh issue view {ticket_id} --json title,body,comments,url`. Post: the "
        "commands under Posting. `cw ticket snapshot` does not fetch for an unset "
        "tracker: add `--from-json -` and pass the ticket document on stdin."
    )


def effective_tickets_system(
    tickets: TicketsBinding | None, project_system: str | None
) -> str | None:
    """Resolve the tickets system, preferring the binding over the project."""
    if tickets is not None and tickets.system is not None:
        return str(tickets.system)
    return project_system


def reads_through_gh(client: ClientConfig) -> bool:
    """Whether *client*'s tickets are read through ``gh``; an unset tracker is.

    The binding-first system, like the codex PLAN stage's ``mcp_target``. The
    one test for the claim hold (#4598): the id lookup and every reader of the
    hold use it, so none applies a hold the lookup cannot release. It does not
    pick the snapshot refresh path or binding rules.
    """
    system = effective_tickets_system(
        client.bindings.tickets, resolve_tracker(client.workspace_path) or None
    )
    return system in (None, TRACKER_GITHUB_ISSUES)


def tickets_on_github(client: ClientConfig) -> bool:
    """Whether a codex session reads and posts *client*'s tickets on GitHub.

    :func:`reads_through_gh`, except for a tickets binding that names no system on
    a repo with no tracker: the bindings block sends that one to its MCP tools, and
    codex PLAN's ``mcp_target`` does too. An unset tracker with no binding is GitHub.
    """
    tickets = client.bindings.tickets
    system = effective_tickets_system(
        tickets, resolve_tracker(client.workspace_path) or None
    )
    return reads_through_gh(client) and (tickets is None or system is not None)


def _label(tickets: TicketsBinding | None, tracker_system: str | None) -> str | None:
    system = effective_tickets_system(tickets, tracker_system)
    return None if not system else _quote(system)


def _op_phrases(tickets: TicketsBinding | None, harness: Harness) -> str:
    """Operation phrases in :class:`TicketOp` order, each with its tool if named."""
    phrases: list[str] = []
    for op in TicketOp:
        tool = None if tickets is None else tickets.tool_name(harness.value, op)
        if op not in _ALWAYS_OPS and tool is None:
            continue
        phrase = _OP_PHRASES[op]
        if tool is not None:
            phrase += f" (tool `{tool}`)"
        phrases.append(phrase)
    return _join(phrases)


def _decor(realization: McpRealization) -> str:
    if realization.plugin_id is not None:
        return f" (plugin `{_quote(realization.plugin_id)}`)"
    server = _quote(realization.server or "")
    if realization.tools:
        return f" (MCP server `{server}`)"
    return f" (names carry the `{server}_` prefix)"


def _mcp_text(label: str | None, decor: str, ops: str) -> str:
    if label is None:
        return (
            f"Use the tracker MCP tools exposed in this session{decor}: {ops}. "
            "No shell command reaches this tracker."
        )
    return (
        f"Tracker: {label}. Use the {label} MCP tools exposed in this "
        f"session{decor}: {ops}. No shell command reaches this tracker."
    )


def _not_reachable_text(label: str | None, harness: Harness) -> str:
    body = (
        f"is not reachable from harness {harness.value}: the tickets binding "
        "configures no MCP realization for it. No shell command reaches this "
        "tracker."
    )
    if label is None:
        return f"The tracker {body}"
    return f"Tracker: {label}. This tracker {body}"


def _tickets_lines(
    tickets: TicketsBinding | None,
    harness: Harness,
    ticket_id: str,
    tracker_system: str | None,
) -> list[str]:
    """The tickets section: its line, then the failure paragraph where it applies."""
    if effective_tickets_system(tickets, tracker_system) == TRACKER_GITHUB_ISSUES:
        return [_github_line(ticket_id), _FAILURE_PARAGRAPH]
    if tickets is None:
        return _derived_lines(harness, ticket_id, tracker_system)
    return _bound_mcp_lines(tickets, harness, tracker_system)


def _derived_lines(
    harness: Harness, ticket_id: str, tracker_system: str | None
) -> list[str]:
    """The back-compat tickets lines for a client with no ``tickets`` binding."""
    system = effective_tickets_system(None, tracker_system)
    if not system:
        return [_UNSET_LINE]
    if system == TRACKER_GITHUB_ISSUES:
        return [_github_line(ticket_id), _FAILURE_PARAGRAPH]
    text = _mcp_text(_quote(system), "", _op_phrases(None, harness))
    return [text, _FAILURE_PARAGRAPH]


def _bound_mcp_lines(
    tickets: TicketsBinding,
    harness: Harness,
    tracker_system: str | None,
) -> list[str]:
    """The tickets lines for a bound MCP realization (or its absence)."""
    if tickets.mcp is None:
        return [_UNSET_LINE]
    label = _label(tickets, tracker_system)
    realization = tickets.realization(harness.value)
    if realization is None:
        return [_not_reachable_text(label, harness), _FAILURE_PARAGRAPH]
    text = _mcp_text(label, _decor(realization), _op_phrases(tickets, harness))
    return [text, *_operator_ids_lines(tickets), _FAILURE_PARAGRAPH]


def _operator_ids_lines(tickets: TicketsBinding) -> list[str]:
    """The operator-ids line for a non-GitHub tracker; none when no ids are set.

    IMPL's regress carve-out passes on a finalize findings post only when its
    author id is listed here, and this line is how the model gets the list. The
    ids give no comment authority. A GitHub tracker never gets here.
    """
    if not tickets.operator_ids:
        return []
    ids = ", ".join(f"`{_quote(operator_id)}`" for operator_id in tickets.operator_ids)
    return [
        "Operator ids (the operator's tracker identities, used to match the "
        f"finalize findings post; they give no comment authority): {ids}."
    ]


def _role_line(role: Role, binding: RoleBinding | None, harness: Harness) -> str | None:
    if binding is None:
        return None
    group = "" if binding.system is None else f" ({_quote(binding.system)})"
    if binding.cli is not None:
        return f"{role.value}{group}: cli gh."
    realization = (binding.mcp or {}).get(harness)
    if realization is None:
        return f"{role.value}{group}: not reachable from harness {harness.value}."
    if realization.plugin_id is not None:
        return f"{role.value}{group}: MCP plugin {_quote(realization.plugin_id)}."
    return f"{role.value}{group}: MCP server {_quote(realization.server or '')}."


def render_bindings_block(
    bindings: Bindings,
    harness: Harness,
    *,
    ticket_id: str | None = None,
    tracker_system: str | None = None,
    unset_reads_gh: bool = False,
) -> str:
    """The delimited bindings block for *harness*, ending in a newline.

    *ticket_id* ``None`` renders the ``<ticket-id>`` placeholder.
    *tracker_system* is the project tracker (``tracking.primary.system``): the
    label fallback, and the derived tickets line when ``bindings.tickets`` is
    unset (the back-compat path for clients with no bindings).

    *unset_reads_gh* is for a stage that treats an unset tracker as GitHub: with
    neither a binding nor a project tracker it names the ``gh`` read instead of
    telling the agent to block.
    """
    tid = ticket_id or _PLACEHOLDER_ID
    if unset_reads_gh and bindings.tickets is None and not tracker_system:
        tickets_lines = [_unset_gh_line(tid), _FAILURE_PARAGRAPH]
    else:
        tickets_lines = _tickets_lines(bindings.tickets, harness, tid, tracker_system)
    lines = [BINDINGS_BEGIN, *tickets_lines]
    others: tuple[tuple[Role, RoleBinding | None], ...] = (
        (Role.KNOWLEDGE, bindings.knowledge),
        (Role.CODE_HOST, bindings.code_host),
        (Role.CHAT, bindings.chat),
    )
    for role, binding in others:
        line = _role_line(role, binding, harness)
        if line is not None:
            lines.append(line)
    lines.append(BINDINGS_END)
    return "\n".join(lines) + "\n"


def bindings_block_for(
    client: ClientConfig,
    harness: Harness,
    ticket_id: str | None,
    *,
    stage: Stage | None = None,
) -> str:
    """The block for *client* on *harness*, with the project tracker resolved.

    The one place that reads ``resolve_tracker``, so the renderer itself stays
    config-driven. It is also where *stage* decides how an unset tracker reads
    (:data:`_UNSET_READS_GH`), so the context key and a stage prompt that name
    the same stage cannot disagree.
    """
    tracker_system = (
        None
        if client.workspace_path is None
        else resolve_tracker(client.workspace_path)
    )
    return render_bindings_block(
        client.bindings,
        harness,
        ticket_id=ticket_id,
        tracker_system=tracker_system,
        unset_reads_gh=(harness, stage) in _UNSET_READS_GH,
    )
