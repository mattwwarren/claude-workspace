"""Native proof that both plan review stations reviewed a returned plan (#4042).

A returned plan on the claude-native lane is signable only when the Claude
Code harness itself recorded a completed Plan Reviewer and a completed Plan
Soundness Reviewer, spawned by the planning session after the returned-plan
transition, each of which read text equal to the final ``.cw/plan.md`` body.
Signoff markers in the plan file are not evidence: a worker writes that file.

The records read here are the harness's own, outside the worktree:

* the parent transcript ``<project>/<csid>.jsonl``, whose assistant
  ``tool_use`` blocks (``name`` Agent or Task) carry ``input.subagent_type``;
* ``<project>/<csid>/subagents/agent-<id>.meta.json``, which names the
  subagent's ``agentType``, the parent ``toolUseId`` and ``finished``;
* ``<project>/<csid>/subagents/agent-<id>.jsonl``, whose Read results carry
  ``toolUseResult.file`` (``filePath``, ``content``, ``startLine``,
  ``numLines``, ``totalLines``).

Any unreadable or missing record is absent evidence (``False``), so the
caller falls back to the route that re-runs both stations. Trust limit: these
files sit in the operator's home directory, the same place cw already reads
the transcript-borne result sentinel from; a worker that can write there can
forge either.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Final

from cw._transcript import locate_transcript, subagent_transcript_paths
from cw._util import claude_project_dir

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cw.models import Session

PLAN_REVIEWER: Final = "Plan Reviewer"
PLAN_SOUNDNESS_REVIEWER: Final = "Plan Soundness Reviewer"
PLAN_STATIONS: Final = frozenset({PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER})
_AGENT_TOOLS: Final = frozenset({"Agent", "Task"})
_BOOKKEEPING_LINE = re.compile(r"<!-- plan-[a-z-]+:.*-->")
# Step 1g stamps the tier after classification; it is pipeline metadata, not
# reviewed plan content.
_SCOPE_TIER_LINE = re.compile(r"\*\*Scope tier:\*\* (?:small|large) \(.*\)")
_META_SUFFIX: Final = ".meta.json"


def normalize_plan_text(text: str) -> str:
    """Drop signoff, bookkeeping and scope-tier lines; collapse blank runs.

    Those lines are stamped around the stations' review, and dropping one
    leaves the blank lines that framed it.
    """
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if _BOOKKEEPING_LINE.fullmatch(stripped) or _SCOPE_TIER_LINE.fullmatch(
            stripped
        ):
            continue
        if not line and lines and not lines[-1]:
            continue
        lines.append(line)
    return "\n".join(lines).strip("\n")


def _records(path: Path) -> Iterator[dict[str, object]]:
    # A worker killed mid-write leaves a line cut inside a multibyte character.
    # Undecodable bytes become U+FFFD, which can never equal the plan text, so a
    # corrupt record is absent evidence instead of a ``UnicodeDecodeError``.
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _station_spawns(transcript: Path, since: datetime) -> dict[str, str]:
    """Map each station spawn's tool_use id to its subagent type."""
    spawns: dict[str, str] = {}
    for record in _records(transcript):
        if record.get("type") != "assistant" or record.get("isSidechain") is True:
            continue
        stamp = _parse_ts(record.get("timestamp"))
        message = record.get("message")
        if stamp is None or stamp < since or not isinstance(message, dict):
            continue
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_input = block.get("input")
            use_id = block.get("id")
            if (
                block.get("name") in _AGENT_TOOLS
                and isinstance(tool_input, dict)
                and tool_input.get("subagent_type") in PLAN_STATIONS
                and isinstance(use_id, str)
            ):
                spawns[use_id] = str(tool_input["subagent_type"])
    return spawns


def _int_field(file: dict[str, object], key: str) -> int | None:
    value = file.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _read_texts(subagent: Path) -> list[str]:
    """Complete file texts the subagent read, chunked reads reassembled."""
    chunks: dict[tuple[str, int], dict[int, str]] = {}
    for record in _records(subagent):
        result = record.get("toolUseResult")
        file = result.get("file") if isinstance(result, dict) else None
        if not isinstance(file, dict):
            continue
        path, content = file.get("filePath"), file.get("content")
        start = _int_field(file, "startLine")
        total = _int_field(file, "totalLines")
        count = _int_field(file, "numLines")
        if not isinstance(path, str) or not isinstance(content, str):
            continue
        if start is None or total is None or count is None or start < 1:
            continue
        lines = chunks.setdefault((path, total), {})
        for offset, line in enumerate(content.split("\n")[:count]):
            lines[start + offset] = line
    texts: list[str] = []
    for (_path, total), lines in chunks.items():
        # The Read tool counts the empty string after a file's final newline as
        # line ``totalLines``; a reader paging by line never asks for it.
        lines.setdefault(total, "")
        if total > 0 and all(n in lines for n in range(1, total + 1)):
            texts.append("\n".join(lines[n] for n in range(1, total + 1)))
    return texts


def _reviewed_stations(
    project_dir: Path, csid: str, spawns: dict[str, str], plan: str
) -> set[str]:
    reviewed: set[str] = set()
    for transcript in subagent_transcript_paths(project_dir, csid):
        meta_path = transcript.with_name(transcript.stem + _META_SUFFIX)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("finished") is not True:
            continue
        station = spawns.get(str(meta.get("toolUseId")))
        if station is None or meta.get("agentType") != station:
            continue
        try:
            texts = _read_texts(transcript)
        except OSError:
            continue
        if any(normalize_plan_text(text) == plan for text in texts):
            reviewed.add(station)
    return reviewed


def _final_text(subagent: Path) -> tuple[datetime, str] | None:
    """The subagent's final message and its time; ``None`` when absent.

    The latest ``SubagentHandback`` report wins over any assistant text,
    including text written after it; without one, the last assistant text.
    """
    handback_final: tuple[datetime, str] | None = None
    text_final: tuple[datetime, str] | None = None
    for record in _records(subagent):
        message = record.get("message")
        stamp = _parse_ts(record.get("timestamp"))
        if record.get("type") != "assistant" or stamp is None:
            continue
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [
            b
            for b in (content if isinstance(content, list) else [])
            if isinstance(b, dict)
        ]
        handback = _handback_message(blocks)
        if handback is not None:
            handback_final = (stamp, handback)
            continue
        texts = [str(b.get("text")) for b in blocks if b.get("type") == "text"]
        if texts:
            text_final = (stamp, "".join(texts))
    return handback_final or text_final


def _handback_message(blocks: list[dict[str, object]]) -> str | None:
    """The ``message`` of a ``SubagentHandback`` call in *blocks*, if any.

    A reviewer may hand its report back through the ``SubagentHandback`` tool
    rather than as its final text; that tool's ``message`` is the report.
    """
    for block in blocks:
        if block.get("type") != "tool_use" or block.get("name") != "SubagentHandback":
            continue
        tool_input = block.get("input")
        if isinstance(tool_input, dict) and isinstance(tool_input.get("message"), str):
            return str(tool_input["message"])
    return None


def _reviewer_messages(
    project_dir: Path, csid: str, spawns: dict[str, str], plan: str
) -> list[tuple[datetime, str]]:
    found: list[tuple[datetime, str]] = []
    for transcript in subagent_transcript_paths(project_dir, csid):
        meta_path = transcript.with_name(transcript.stem + _META_SUFFIX)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("finished") is not True:
            continue
        if spawns.get(str(meta.get("toolUseId"))) != PLAN_REVIEWER:
            continue
        if meta.get("agentType") != PLAN_REVIEWER:
            continue
        try:
            texts = _read_texts(transcript)
            final = _final_text(transcript)
        except OSError:
            continue
        if final is not None and any(normalize_plan_text(t) == plan for t in texts):
            found.append(final)
    return found


def reviewer_final_message(
    session: Session, plan_text: str, *, since: datetime
) -> str | None:
    """The newest finished Plan Reviewer's final message over *plan_text*.

    The reviewer must be spawned by the session at or after *since* and must
    have read text equal to *plan_text*; any unreadable or missing record is
    ``None``, so ``cw dev-queue plan-ledger record`` falls back to
    ``--reviewer-output``.
    """
    if session.worktree_path is None:
        return None
    project_dir = claude_project_dir(session.worktree_path)
    transcript = locate_transcript(
        project_dir=project_dir,
        claude_session_id=session.claude_session_id,
        surface_ref=session.surface_ref,
        started_at=session.started_at,
    )
    plan = normalize_plan_text(plan_text)
    if transcript is None or not plan:
        return None
    try:
        spawns = _station_spawns(transcript, since)
        found = _reviewer_messages(project_dir, transcript.stem, spawns, plan)
    except OSError:
        return None
    if not found:
        return None
    return max(found, key=lambda item: item[0])[1]


def native_stations_reviewed(
    session: Session, plan_text: str, *, since: datetime
) -> bool:
    """True only when both stations, spawned after *since*, reviewed *plan_text*."""
    if session.worktree_path is None:
        return False
    project_dir = claude_project_dir(session.worktree_path)
    transcript = locate_transcript(
        project_dir=project_dir,
        claude_session_id=session.claude_session_id,
        surface_ref=session.surface_ref,
        started_at=session.started_at,
    )
    plan = normalize_plan_text(plan_text)
    if transcript is None or not plan:
        return False
    try:
        spawns = _station_spawns(transcript, since)
        if set(spawns.values()) != PLAN_STATIONS:
            return False
        reviewed = _reviewed_stations(project_dir, transcript.stem, spawns, plan)
    except OSError:
        return False
    return reviewed == PLAN_STATIONS
