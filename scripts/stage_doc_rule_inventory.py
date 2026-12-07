"""Inventory the ticket-cited rules in the four core auto-dev stage docs (#4110).

RFC 0022 K3. Read-only and offline: it reads the plan, impl, review and
finalize stage docs, cuts each into blocks, and lists every block that cites a
ticket (the K2 guard's regex) as one *row*. A reviewer classifies each row as
``enforced``, ``guidance`` or ``obsolete`` with evidence, and the tool renders
the committed findings doc from that snapshot. It makes no model call, runs no
git and touches no network.

Run (default repo is the checkout holding this script):

    uv run python scripts/stage_doc_rule_inventory.py extract
    uv run python scripts/stage_doc_rule_inventory.py validate [--repo PATH]
    uv run python scripts/stage_doc_rule_inventory.py render
    uv run python scripts/stage_doc_rule_inventory.py check

``extract`` writes the YAML snapshot and keeps the dispositions of rows whose
id is unchanged. ``validate`` checks the snapshot shape and arithmetic, and
with ``--repo`` also that every enforced row's evidence resolves. ``render``
writes the findings doc. ``check`` reports drift between the snapshot and the
live stage docs. Exit codes: 0 ok, 1 findings, 2 usage error.

Measure: characters are Python ``str`` length of the UTF-8 decoded file, not
bytes (the K1 pins count bytes). Every line of a doc lands in exactly one row
or in the not-ticket-cited remainder, so a doc's row characters plus its
remainder equal its length.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import click
import yaml

from cw.cli import main as cw_main
from cw.contract_manifest import STRICT_RANGE_TAG, STRICT_TAG
from cw.markdown_fence import classify_lines, fence_for

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
STAGES: Final = ("plan", "impl", "review", "finalize")
STAGE_FILES: Final[dict[str, str]] = {
    "plan": ".claude/commands/auto-dev-plan.md",
    "impl": ".claude/commands/auto-dev-impl.md",
    "review": ".claude/commands/auto-dev-review.md",
    "finalize": ".claude/commands/auto-dev-finalize.md",
}
DEFAULT_SNAPSHOT: Final = "docs/stage-doc-rule-inventory-2026-12.yaml"
DEFAULT_FINDINGS: Final = "docs/stage-doc-rule-inventory-2026-12.md"
SCHEMA_VERSION: Final = 1
DISPOSITIONS: Final = ("enforced", "guidance", "obsolete")
UNCLASSIFIED: Final = "unclassified"
EVIDENCE_KINDS: Final = ("command", "script", "src", "test")
DOC_INVOKED: Final = "doc-invoked"
KIND_PREFIX: Final[dict[str, str]] = {
    "script": ".claude/scripts/",
    "src": "src/",
    "test": "tests/",
}
SYMBOL_REQUIRED: Final = ("src", "test")
CARRIED_KEYS: Final = (
    "disposition",
    "incidental",
    "evidence",
    "reason",
    "note",
    "pinned_by",
)
K2_MODULE: Final = "tests.test_shipped_doc_ticket_refs_guard"
K2_ATTR: Final = "_TICKET_REF"
SNIPPET_LIMIT: Final = 120
MIN_COMMAND_WORDS: Final = 2
ID_HEX_LENGTH: Final = 8
PERCENT: Final = 100
YAML_WIDTH: Final = 100
EXIT_OK: Final = 0
EXIT_FINDINGS: Final = 1
EXIT_USAGE: Final = 2
PIPE_STAND_IN: Final = "¦"
COMMENT_OPEN: Final = "<!--"
COMMENT_SAFE: Final = "<! --"

_HEADING = re.compile(r"#{1,6} ")
_LIST_ITEM = re.compile(r"(?:[-*+] |\d+[.)] )")


# ---------------------------------------------------------------- segmenter


@dataclass(frozen=True)
class Row:
    """One ticket-cited block of a stage doc."""

    id: str
    start_line: int
    end_line: int
    kind: str
    chars: int
    refs: list[str]
    contract_id: str | None
    snippet: str


@dataclass(frozen=True)
class Segmentation:
    """The rows of one doc plus the characters no row owns."""

    rows: list[Row]
    uncited_chars: int
    chars: int


@dataclass
class _Block:
    kind: str
    start: int
    end: int
    contract_id: str | None


@dataclass
class _Cursor:
    blocks: list[_Block]
    current: _Block | None
    pending: str | None
    remainder: int


def _open(cur: _Cursor, index: int, kind: str) -> None:
    block = _Block(kind, index, index + 1, cur.pending)
    cur.blocks.append(block)
    cur.current = block
    cur.pending = None


def _extend(cur: _Cursor, index: int) -> None:
    if cur.current is not None:
        cur.current.end = index + 1


def _step_fence(cur: _Cursor, index: int) -> None:
    if cur.current is not None and cur.current.kind == "fence":
        _extend(cur, index)
    else:
        _open(cur, index, "fence")


def _joins(cur: _Cursor, kind: str) -> bool:
    return cur.current is not None and cur.current.kind == kind


def _step_text(cur: _Cursor, index: int, line: str) -> None:
    """Advance the cursor over one ``text`` line (never a fence or table line)."""
    body = (line.splitlines() or [""])[0]
    tag = STRICT_TAG.match(body)
    if not body.strip():
        cur.current = None
        cur.pending = None
        cur.remainder += len(line)
    elif tag is not None or STRICT_RANGE_TAG.match(body):
        cur.current = None
        cur.pending = tag.group(1) if tag is not None else cur.pending
        cur.remainder += len(line)
    elif _HEADING.match(body):
        _open(cur, index, "heading")
        cur.current = None
    elif body.startswith(">"):
        if _joins(cur, "blockquote"):
            _extend(cur, index)
        else:
            _open(cur, index, "blockquote")
    elif _LIST_ITEM.match(body):
        _open(cur, index, "list-item")
    elif _joins(cur, "paragraph") or _joins(cur, "list-item"):
        _extend(cur, index)
    else:
        _open(cur, index, "paragraph")


def split_blocks(lines: Sequence[str]) -> tuple[list[_Block], int]:
    """Cut *lines* into blocks; also return the characters of blank and tag lines."""
    cur = _Cursor([], None, None, 0)
    for index, (line, kind) in enumerate(
        zip(lines, classify_lines(lines), strict=True)
    ):
        if kind == "fence":
            _step_fence(cur, index)
        elif kind == "table":
            _open(cur, index, "table-row")
            cur.current = None
        else:
            _step_text(cur, index, line)
    return cur.blocks, cur.remainder


def _snippet(text: str) -> str:
    return " ".join(text.split())[:SNIPPET_LIMIT].rstrip()


def segment(text: str, ticket_ref: re.Pattern[str], stage: str) -> Segmentation:
    """Cut *text* into blocks and keep the ticket-cited ones as rows."""
    lines = text.splitlines(keepends=True)
    blocks, uncited = split_blocks(lines)
    rows: list[Row] = []
    seen: dict[str, int] = {}
    for block in blocks:
        block_text = "".join(lines[block.start : block.end])
        refs = [m.group(0) for m in ticket_ref.finditer(block_text)]
        if not refs:
            uncited += len(block_text)
            continue
        digest = hashlib.sha256(block_text.encode("utf-8")).hexdigest()
        base = f"{stage}-{digest[:ID_HEX_LENGTH]}"
        seen[base] = seen.get(base, 0) + 1
        row_id = base if seen[base] == 1 else f"{base}-{seen[base]}"
        rows.append(
            Row(
                id=row_id,
                start_line=block.start + 1,
                end_line=block.end,
                kind=block.kind,
                chars=len(block_text),
                refs=refs,
                contract_id=block.contract_id,
                snippet=_snippet(block_text),
            )
        )
    return Segmentation(rows=rows, uncited_chars=uncited, chars=len(text))


def rfc_paragraph_chars(text: str, ticket_ref: re.Pattern[str]) -> int:
    """Characters of blank-line paragraphs (fences atomic) that hold a ref."""
    lines = text.splitlines(keepends=True)
    total = 0
    chunk: list[str] = []
    for line, kind in [*zip(lines, classify_lines(lines), strict=True), ("", "end")]:
        if kind == "end" or (kind == "text" and not line.strip()):
            joined = "".join(chunk)
            total += len(joined) if ticket_ref.search(joined) else 0
            chunk = []
        else:
            chunk.append(line)
    return total


def load_ticket_ref(repo_root: Path | None = None) -> re.Pattern[str]:
    """Return the K2 guard's compiled ticket regex, by import (never a copy)."""
    root = str(repo_root or REPO_ROOT)
    added = root not in sys.path
    if added:
        sys.path.insert(0, root)
    try:
        module = importlib.import_module(K2_MODULE)
    finally:
        if added:
            sys.path.remove(root)
    pattern = getattr(module, K2_ATTR)
    if not isinstance(pattern, re.Pattern):
        msg = f"{K2_MODULE}.{K2_ATTR} is not a compiled pattern"
        raise TypeError(msg)
    return pattern


# ----------------------------------------------------------------- snapshot


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def _docs(snapshot: Mapping[str, object]) -> list[tuple[str, dict[str, object]]]:
    found = _as_dict(snapshot.get("docs"))
    keys = [k for k in STAGES if k in found] + [k for k in found if k not in STAGES]
    return [(k, _as_dict(found[k])) for k in keys]


def _row_dict(row: Row) -> dict[str, object]:
    return {
        "id": row.id,
        "start_line": row.start_line,
        "end_line": row.end_line,
        "kind": row.kind,
        "chars": row.chars,
        "refs": list(row.refs),
        "contract_id": row.contract_id,
        "snippet": row.snippet,
        "disposition": UNCLASSIFIED,
        "incidental": None,
    }


def build_snapshot(
    texts: Mapping[str, str], ticket_ref: re.Pattern[str]
) -> dict[str, object]:
    """Segment every stage doc into an all-unclassified snapshot."""
    docs: dict[str, object] = {}
    for stage in STAGES:
        text = texts[stage]
        seg = segment(text, ticket_ref, stage)
        docs[stage] = {
            "file": STAGE_FILES[stage],
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "chars": seg.chars,
            "uncited_chars": seg.uncited_chars,
            "rfc_paragraph_chars": rfc_paragraph_chars(text, ticket_ref),
            "rows": [_row_dict(r) for r in seg.rows],
        }
    return {"version": SCHEMA_VERSION, "docs": docs}


def _rows_by_id(snapshot: Mapping[str, object]) -> dict[str, dict[str, object]]:
    found: dict[str, dict[str, object]] = {}
    for _stage, doc in _docs(snapshot):
        for raw in _as_list(doc.get("rows")):
            row = _as_dict(raw)
            found[str(row.get("id"))] = row
    return found


def merge_dispositions(
    new: Mapping[str, object], old: Mapping[str, object]
) -> tuple[dict[str, object], list[str]]:
    """Carry classifications from *old* to rows of *new* with the same id.

    Returns the merged snapshot and the ids that exist only in *old*.
    """
    old_rows = _rows_by_id(old)
    docs: dict[str, object] = {}
    for stage, doc in _docs(new):
        rows: list[dict[str, object]] = []
        for raw in _as_list(doc.get("rows")):
            row = _as_dict(raw)
            kept = old_rows.get(str(row.get("id")), {})
            rows.append({**row, **{k: kept[k] for k in CARRIED_KEYS if k in kept}})
        docs[stage] = {**doc, "rows": rows}
    removed = [i for i in old_rows if i not in _rows_by_id(new)]
    return {**new, "docs": docs}, removed


# --------------------------------------------------------------- validation


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _entry_problems(entry: dict[str, object]) -> list[str]:
    kind = entry.get("kind")
    problems: list[str] = []
    if kind not in EVIDENCE_KINDS:
        problems.append(f"kind must be one of {', '.join(EVIDENCE_KINDS)}")
    if not _nonempty(entry.get("what")):
        problems.append("what is required")
    if "mode" in entry and entry["mode"] != DOC_INVOKED:
        problems.append(f"mode must be {DOC_INVOKED}")
    if kind == "command" and not _nonempty(entry.get("command")):
        problems.append("command is required")
    if isinstance(kind, str) and kind in KIND_PREFIX:
        path = entry.get("path")
        if not (isinstance(path, str) and path.startswith(KIND_PREFIX[kind])):
            problems.append(f"path must be under {KIND_PREFIX[kind]}")
        if kind in SYMBOL_REQUIRED and not _nonempty(entry.get("symbol")):
            problems.append("symbol is required")
    return problems


def _evidence_problems(row: dict[str, object]) -> list[str]:
    entries = _as_list(row.get("evidence"))
    if not entries:
        return ["enforced row needs evidence"]
    problems: list[str] = []
    for index, raw in enumerate(entries):
        problems += [f"evidence[{index}]: {p}" for p in _entry_problems(_as_dict(raw))]
    return problems


def _disposition_problems(row: dict[str, object]) -> list[str]:
    disposition = row.get("disposition")
    problems: list[str] = []
    if disposition == UNCLASSIFIED:
        problems.append("unclassified")
    elif disposition not in DISPOSITIONS:
        problems.append(f"invalid disposition '{disposition}'")
    if not isinstance(row.get("incidental"), bool):
        problems.append("incidental must be true or false")
    if disposition == "enforced":
        problems += _evidence_problems(row)
    if disposition == "obsolete" and not _nonempty(row.get("reason")):
        problems.append("obsolete row needs a reason")
    return problems


def _row_problems(stage: str, row: dict[str, object], seen: set[str]) -> list[str]:
    row_id = str(row.get("id"))
    problems: list[str] = []
    if row_id in seen:
        problems.append(f"duplicate id {row_id}")
    seen.add(row_id)
    if not (_is_int(row.get("start_line")) and _is_int(row.get("end_line"))):
        problems.append("start_line and end_line must be integers")
    if not _is_int(row.get("chars")):
        problems.append("chars must be an integer")
    return [f"{stage} {row_id}: {p}" for p in [*problems, *_disposition_problems(row)]]


def _order_problems(stage: str, rows: list[dict[str, object]]) -> list[str]:
    problems: list[str] = []
    prev_end = 0
    for row in rows:
        start, end = row.get("start_line"), row.get("end_line")
        if not (isinstance(start, int) and isinstance(end, int)):
            continue
        if start <= prev_end or end < start:
            problems.append(f"{stage} {row.get('id')}: rows out of order or overlap")
        prev_end = end
    return problems


def _doc_problems(stage: str, doc: dict[str, object], seen: set[str]) -> list[str]:
    rows = [_as_dict(r) for r in _as_list(doc.get("rows"))]
    problems: list[str] = []
    for row in rows:
        problems += _row_problems(stage, row, seen)
    problems += _order_problems(stage, rows)
    row_chars = sum(c for r in rows if isinstance(c := r.get("chars"), int))
    chars, uncited = doc.get("chars"), doc.get("uncited_chars")
    if not (_is_int(chars) and _is_int(uncited)):
        problems.append(f"{stage}: chars and uncited_chars must be integers")
    elif row_chars + int(str(uncited)) != chars:
        problems.append(
            f"{stage}: row chars {row_chars} + uncited {uncited} != {chars} "
            "(sum identity broken)"
        )
    return problems


def validate_snapshot(snapshot: Mapping[str, object]) -> list[str]:
    """Return every shape, classification and arithmetic problem found."""
    problems: list[str] = []
    if snapshot.get("version") != SCHEMA_VERSION:
        problems.append(f"version must be {SCHEMA_VERSION}")
    docs = dict(_docs(snapshot))
    seen: set[str] = set()
    for stage in STAGES:
        if stage not in docs:
            problems.append(f"doc {stage} missing")
        else:
            problems += _doc_problems(stage, docs[stage], seen)
    return problems


# ----------------------------------------------------------------- evidence


def _resolve_command(command: str) -> str | None:
    words = command.split()
    if len(words) < MIN_COMMAND_WORDS or words[0] != "cw":
        return f"command must be 'cw <subcommand> ...': {command}"
    ctx = click.Context(cw_main)
    cmd: click.Command = cw_main
    for word in words[1:]:
        sub = cmd.get_command(ctx, word) if isinstance(cmd, click.Group) else None
        if sub is None:
            return f"unknown cw command: {command}"
        ctx = click.Context(sub, parent=ctx)
        cmd = sub
    return None


def _node_names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else []
    if isinstance(node, ast.AnnAssign):
        targets = [node.target]
    return [t.id for t in targets if isinstance(t, ast.Name)]


def _defines(body: list[ast.stmt], parts: list[str]) -> bool:
    head, rest = parts[0], parts[1:]
    for node in body:
        if head not in _node_names(node):
            continue
        if not rest:
            return True
        if isinstance(node, ast.ClassDef) and _defines(node.body, rest):
            return True
    return False


def _resolve_symbol(path: Path, symbol: str) -> str | None:
    if path.suffix != ".py":
        return f"symbol given for a non-Python file: {path.name}"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parts = symbol.split(".")
    if _defines(tree.body, parts):
        return None
    # A bare name also matches a nested definition, such as a test method.
    nested = {
        n
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt)
        for n in _node_names(node)
    }
    if len(parts) == 1 and parts[0] in nested:
        return None
    return f"symbol not defined in {path.name}: {symbol}"


def resolve_evidence(entry: Mapping[str, object], repo: Path) -> str | None:
    """Return a problem string, or None when *entry* resolves in *repo*."""
    kind = entry.get("kind")
    if kind == "command":
        return _resolve_command(str(entry.get("command", "")))
    path = entry.get("path")
    prefix = KIND_PREFIX.get(str(kind))
    if not (isinstance(path, str) and prefix and path.startswith(prefix)):
        return f"path must be under {prefix}"
    full = repo / path
    if ".." in Path(path).parts or not full.is_file():
        return f"file not found: {path}"
    symbol = entry.get("symbol")
    return None if symbol is None else _resolve_symbol(full, str(symbol))


def validate_evidence(snapshot: Mapping[str, object], repo: Path) -> list[str]:
    """Resolve every enforced row's evidence against *repo*."""
    problems: list[str] = []
    for row_id, row in _rows_by_id(snapshot).items():
        if row.get("disposition") != "enforced":
            continue
        for index, raw in enumerate(_as_list(row.get("evidence"))):
            problem = resolve_evidence(_as_dict(raw), repo)
            if problem is not None:
                problems.append(f"{row_id}: evidence[{index}]: {problem}")
    return problems


# ------------------------------------------------------------------- totals


@dataclass(frozen=True)
class Totals:
    """Row and character totals of one doc, or of all docs together."""

    rows: int
    rows_by_disposition: dict[str, int]
    chars_by_disposition: dict[str, int]
    uncited_chars: int
    chars: int
    incidental_guidance_chars: int
    doc_invoked_enforced_chars: int
    rfc_paragraph_chars: int


def _is_doc_invoked(row: dict[str, object]) -> bool:
    entries = [_as_dict(e) for e in _as_list(row.get("evidence"))]
    return bool(entries) and all(e.get("mode") == DOC_INVOKED for e in entries)


def _doc_totals(doc: dict[str, object]) -> Totals:
    keys = (*DISPOSITIONS, UNCLASSIFIED)
    rows_by = dict.fromkeys(keys, 0)
    chars_by = dict.fromkeys(keys, 0)
    incidental = doc_invoked = 0
    rows = [_as_dict(r) for r in _as_list(doc.get("rows"))]
    for row in rows:
        key = str(row.get("disposition"))
        chars = int(str(row.get("chars", 0)))
        rows_by[key] = rows_by.get(key, 0) + 1
        chars_by[key] = chars_by.get(key, 0) + chars
        incidental += chars if key == "guidance" and row.get("incidental") else 0
        doc_invoked += chars if key == "enforced" and _is_doc_invoked(row) else 0
    return Totals(
        rows=len(rows),
        rows_by_disposition=rows_by,
        chars_by_disposition=chars_by,
        uncited_chars=int(str(doc.get("uncited_chars", 0))),
        chars=int(str(doc.get("chars", 0))),
        incidental_guidance_chars=incidental,
        doc_invoked_enforced_chars=doc_invoked,
        rfc_paragraph_chars=int(str(doc.get("rfc_paragraph_chars", 0))),
    )


def compute_totals(snapshot: Mapping[str, object]) -> dict[str, Totals]:
    """Per-doc totals, computed from the rows."""
    return {stage: _doc_totals(doc) for stage, doc in _docs(snapshot)}


def grand_total(totals: Mapping[str, Totals]) -> Totals:
    """Sum of every doc's totals."""
    parts = list(totals.values())
    keys = (*DISPOSITIONS, UNCLASSIFIED)
    return Totals(
        rows=sum(t.rows for t in parts),
        rows_by_disposition={
            k: sum(t.rows_by_disposition[k] for t in parts) for k in keys
        },
        chars_by_disposition={
            k: sum(t.chars_by_disposition[k] for t in parts) for k in keys
        },
        uncited_chars=sum(t.uncited_chars for t in parts),
        chars=sum(t.chars for t in parts),
        incidental_guidance_chars=sum(t.incidental_guidance_chars for t in parts),
        doc_invoked_enforced_chars=sum(t.doc_invoked_enforced_chars for t in parts),
        rfc_paragraph_chars=sum(t.rfc_paragraph_chars for t in parts),
    )


# ------------------------------------------------------------------- render


def _clean(text: object) -> str:
    """One-line free text safe for a bullet: collapsed, no HTML comment opener."""
    return " ".join(str(text).split()).replace(COMMENT_OPEN, COMMENT_SAFE)


def format_snippet(raw: str) -> str:
    """A code span for *raw*: no pipe, no comment opener, fence sized to the body."""
    text = _clean(raw).replace("|", PIPE_STAND_IN)
    fence = fence_for(text)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _pct(part: int, whole: int) -> str:
    return f"{PERCENT * part / whole:.1f}%" if whole else "0.0%"


def _chars_cell(chars: int, whole: int, rows: int | None = None) -> str:
    suffix = "" if rows is None else f", {rows} rows"
    return f"{chars:,} ({_pct(chars, whole)}{suffix})"


def _table_row(label: str, t: Totals) -> str:
    cells = [
        label,
        str(t.rows),
        *(
            _chars_cell(t.chars_by_disposition[d], t.chars, t.rows_by_disposition[d])
            for d in DISPOSITIONS
        ),
        _chars_cell(t.uncited_chars, t.chars),
        _chars_cell(t.chars, t.chars),
    ]
    return "| " + " | ".join(cells) + " |"


def _summary_table(totals: Mapping[str, Totals]) -> list[str]:
    head = "| Doc | Rows | Enforced | Guidance | Obsolete | Not ticket-cited | Total |"
    lines = [head, "|---|---|---|---|---|---|---|"]
    lines += [_table_row(stage, t) for stage, t in totals.items()]
    lines.append(_table_row("Total", grand_total(totals)))
    return lines


def _informational(totals: Mapping[str, Totals]) -> list[str]:
    lines: list[str] = []
    for stage, t in totals.items():
        row_chars = t.chars - t.uncited_chars
        cells = (
            f"incidental guidance {_chars_cell(t.incidental_guidance_chars, t.chars)}",
            f"doc-invoked {_chars_cell(t.doc_invoked_enforced_chars, t.chars)}",
            f"RFC paragraph-level {_chars_cell(t.rfc_paragraph_chars, t.chars)} "
            f"against {_chars_cell(row_chars, t.chars)} in rows",
        )
        lines.append(f"- {stage}: " + "; ".join(cells))
    return lines


def _evidence_line(entry: dict[str, object]) -> str:
    kind = str(entry.get("kind"))
    target = str(entry.get("command") or entry.get("path"))
    if entry.get("symbol"):
        target += f"::{entry['symbol']}"
    mode = f" [{DOC_INVOKED}]" if entry.get("mode") == DOC_INVOKED else ""
    return f"  - evidence {kind} `{target}`{mode}: {_clean(entry.get('what', ''))}"


def _row_lines(row: dict[str, object]) -> list[str]:
    refs = ", ".join(str(r) for r in _as_list(row.get("refs")))
    contract = f"; contract `{row['contract_id']}`" if row.get("contract_id") else ""
    flag = "yes" if row.get("incidental") else "no"
    lines = [
        f"- `{row.get('id')}` lines {row.get('start_line')}-{row.get('end_line')}, "
        f"{row.get('chars')} chars, {row.get('kind')}; refs {refs}{contract}; "
        f"incidental {flag}",
        f"  - {format_snippet(str(row.get('snippet', '')))}",
    ]
    lines += [_evidence_line(_as_dict(e)) for e in _as_list(row.get("evidence"))]
    for key in ("reason", "note"):
        if row.get(key):
            lines.append(f"  - {key}: {_clean(row[key])}")
    pinned = ", ".join(str(p) for p in _as_list(row.get("pinned_by")))
    if pinned:
        lines.append(f"  - pinned by (informational): {pinned}")
    return lines


def _doc_rows(stage: str, doc: dict[str, object]) -> list[str]:
    rows = [_as_dict(r) for r in _as_list(doc.get("rows"))]
    lines = ["", f"## Rows: {stage} (`{doc.get('file')}`)"]
    for disposition in (*DISPOSITIONS, UNCLASSIFIED):
        chosen = [r for r in rows if r.get("disposition") == disposition]
        if not chosen:
            continue
        lines += ["", f"### {stage}: {disposition} ({len(chosen)})", ""]
        for row in chosen:
            lines += _row_lines(row)
    return lines


def _observations(snapshot: Mapping[str, object], grand: Totals) -> list[str]:
    rows = list(_rows_by_id(snapshot).values())
    multi = sum(1 for r in rows if len(_as_list(r.get("refs"))) > 1)
    headings = sum(1 for r in rows if r.get("kind") == "heading")
    tagged = sum(1 for r in rows if r.get("contract_id"))
    incidental = sum(1 for r in rows if r.get("incidental"))
    return [
        f"- {grand.rows} rows hold {grand.chars - grand.uncited_chars:,} of "
        f"{grand.chars:,} characters.",
        f"- {incidental} rows are incidental (the ref is pure provenance): "
        "stripping the ref settles them.",
        f"- {multi} rows cite more than one ticket; {headings} are heading lines; "
        f"{tagged} sit directly under a contract tag.",
        f"- {grand.rows_by_disposition['enforced']} rows are enforced, of which "
        f"{_chars_cell(grand.doc_invoked_enforced_chars, grand.chars)} is "
        "doc-invoked.",
    ]


_METHOD: Final = (
    "- Characters are Python `str` length of the UTF-8 decoded file, not bytes. "
    "The K1 size pins count bytes, so the two differ for these files.",
    "- A row is a block holding at least one match of the K2 guard's ticket "
    "regex, loaded by import. Blocks are cut at blank lines, strict contract "
    "tag lines, heading lines, fence runs and top-level list items. A fence "
    "run, a table line, a heading line and a block quote are each one block; "
    "refs inside fences count.",
    "- Every line of a doc lands in one row or in the not-ticket-cited "
    "remainder (blank lines, tag lines, blocks with no ref), so row characters "
    "plus the remainder equal the file.",
    "- enforced: a mechanism that does not rely on the model reading the prose "
    "blocks the violation or records it, and it covers every operative "
    "obligation in the row. Part coverage is guidance with a note.",
    "- guidance: still needed, not mechanically enforced. This is the default "
    "when evidence is missing.",
    "- obsolete: the feature or ticket is removed or superseded, or the text "
    "contradicts current code; the reason cites the evidence.",
    "- A doc-pin test that greps the prose does not make a row enforced; it is "
    "listed as informational `pinned_by` only, and an absent note does not mean "
    "unpinned.",
    "- incidental: the ticket ref is pure provenance and the rule stands without it.",
)

_LIMITATIONS: Final = (
    "- A heading row counts the heading line only; uncited body beneath a "
    "cited heading is in the remainder, so rows undercount what a cited "
    "heading governs.",
    "- Rows split a paragraph at top-level list items, so the row total is "
    "finer than the RFC's paragraph-level figure.",
    "- The snapshot is a point in time. `check` reports drift against the "
    "live docs; no test ties this doc to them.",
    "- Snippets replace a pipe with U+00A6 and break up an HTML comment "
    "opener, so they stay safe in a table cell or a tag scan.",
)

_REPRODUCE: Final = (
    "uv run python scripts/stage_doc_rule_inventory.py extract",
    "uv run python scripts/stage_doc_rule_inventory.py validate --repo .",
    "uv run python scripts/stage_doc_rule_inventory.py render",
    "uv run python scripts/stage_doc_rule_inventory.py check",
)


def render_markdown(snapshot: Mapping[str, object]) -> str:
    """Render the findings doc; every figure is computed from the rows."""
    totals = compute_totals(snapshot)
    grand = grand_total(totals)
    out = [
        "# Stage-doc rule inventory, ticket-cited rules in the core stage docs (#4110)",
        "",
        f"Generated by `scripts/stage_doc_rule_inventory.py render` from "
        f"`{DEFAULT_SNAPSHOT}`. Do not edit this file; edit the YAML and render again.",
        "",
        "## Summary",
        "",
        *_summary_table(totals),
        "",
        "## Method",
        "",
        *_METHOD,
        "",
        "## RFC cross-check and informational figures",
        "",
        *_informational(totals),
        "",
        "## Observations",
        "",
        *_observations(snapshot, grand),
    ]
    for stage, doc in _docs(snapshot):
        out += _doc_rows(stage, doc)
    out += ["", "## Limitations", "", *_LIMITATIONS, "", "## Reproduce", ""]
    out += ["```", *_REPRODUCE, "```"]
    return "\n".join(line.rstrip() for line in out) + "\n"


# -------------------------------------------------------------------- drift


def check_drift(
    snapshot: Mapping[str, object], repo: Path, ticket_ref: re.Pattern[str]
) -> list[str]:
    """Compare the snapshot with the live stage docs: sha256 and row ids."""
    problems: list[str] = []
    for stage, doc in _docs(snapshot):
        path = repo / str(doc.get("file"))
        if not path.is_file():
            problems.append(f"{stage}: live doc missing: {doc.get('file')}")
            continue
        text = path.read_bytes().decode("utf-8")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != doc.get("sha256"):
            problems.append(f"{stage}: sha256 differs from the snapshot")
        live = {r.id for r in segment(text, ticket_ref, stage).rows}
        kept = {str(_as_dict(r).get("id")) for r in _as_list(doc.get("rows"))}
        problems += [
            f"{stage}: row added since snapshot: {i}" for i in sorted(live - kept)
        ]
        problems += [
            f"{stage}: row gone since snapshot: {i}" for i in sorted(kept - live)
        ]
    return problems


# ---------------------------------------------------------------------- CLI


def _read_texts(root: Path) -> dict[str, str] | None:
    texts: dict[str, str] = {}
    for stage in STAGES:
        path = root / STAGE_FILES[stage]
        if not path.is_file():
            print(f"error: stage doc not found: {STAGE_FILES[stage]}", file=sys.stderr)
            return None
        texts[stage] = path.read_bytes().decode("utf-8")
    return texts


def _load_snapshot(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        print(f"error: snapshot not found: {path}", file=sys.stderr)
        return None
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        print(f"error: snapshot is not a mapping: {path}", file=sys.stderr)
        return None
    return _as_dict(loaded)


def _write_snapshot(path: Path, snapshot: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(
        dict(snapshot), sort_keys=False, allow_unicode=True, width=YAML_WIDTH
    )
    path.write_text(body, encoding="utf-8")


def _paths(args: argparse.Namespace) -> tuple[Path, Path]:
    root: Path = args.repo or REPO_ROOT
    snapshot: Path = args.snapshot or root / DEFAULT_SNAPSHOT
    return root, snapshot


def _cmd_extract(args: argparse.Namespace) -> int:
    root, path = _paths(args)
    texts = _read_texts(root)
    if texts is None:
        return EXIT_USAGE
    snapshot = build_snapshot(texts, load_ticket_ref())
    old = _load_snapshot(path) if path.is_file() else None
    if old is not None:
        snapshot, removed = merge_dispositions(snapshot, old)
        if removed:
            print(f"removed rows: {', '.join(removed)}", file=sys.stderr)
    _write_snapshot(path, snapshot)
    print(f"wrote {path}: {grand_total(compute_totals(snapshot)).rows} rows")
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    _root, path = _paths(args)
    snapshot = _load_snapshot(path)
    if snapshot is None:
        return EXIT_USAGE
    problems = validate_snapshot(snapshot)
    if args.repo is not None:
        problems += validate_evidence(snapshot, args.repo)
    for problem in problems:
        print(problem)
    print(f"{len(problems)} problem(s)")
    return EXIT_FINDINGS if problems else EXIT_OK


def _cmd_render(args: argparse.Namespace) -> int:
    root, path = _paths(args)
    snapshot = _load_snapshot(path)
    if snapshot is None:
        return EXIT_USAGE
    out: Path = args.out or root / DEFAULT_FINDINGS
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_markdown(snapshot), encoding="utf-8")
    print(f"wrote {out}")
    return EXIT_OK


def _cmd_check(args: argparse.Namespace) -> int:
    root, path = _paths(args)
    snapshot = _load_snapshot(path)
    if snapshot is None:
        return EXIT_USAGE
    problems = check_drift(snapshot, root, load_ticket_ref())
    for problem in problems:
        print(problem)
    print(f"{len(problems)} drift finding(s)")
    return EXIT_FINDINGS if problems else EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, helptext in (
        ("extract", "segment the docs and write the YAML snapshot"),
        ("validate", "check the snapshot; with --repo also resolve evidence"),
        ("render", "write the findings doc from the snapshot"),
        ("check", "report drift between the snapshot and the live docs"),
    ):
        cmd = sub.add_parser(name, help=helptext)
        cmd.add_argument("--repo", type=Path, default=None)
        cmd.add_argument("--snapshot", type=Path, default=None)
        if name == "render":
            cmd.add_argument("--out", type=Path, default=None)
    return parser


_COMMANDS: Final = {
    "extract": _cmd_extract,
    "validate": _cmd_validate,
    "render": _cmd_render,
    "check": _cmd_check,
}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""
    args = _build_parser().parse_args(argv)
    return _COMMANDS[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
