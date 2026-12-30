"""Inventory cw command references, callers and local usage (RFC 0026 S2, #4418).

Run with the installed tool's interpreter, so that references are compared with
the installed command tree (``uv run python`` measures the source tree):

    <cw-venv>/bin/python scripts/inventory_cw_usage.py check
    <cw-venv>/bin/python scripts/inventory_cw_usage.py docs
    <cw-venv>/bin/python scripts/inventory_cw_usage.py callers
    <cw-venv>/bin/python scripts/inventory_cw_usage.py usage \
        [--home ~] [--since ISO] [--until ISO]

Read-only and offline: no process is started and no network is touched. Each
subcommand prints one JSON object.

* ``check``: broken links, unknown commands and options, and examples cw would
  refuse, on the operator pages. The only subcommand that exits 1 on a finding.
* ``docs``: ``cw`` commands, long options, slash commands and script paths that
  the README, the files it links, the packaged docs and the other top-level docs
  name but the command tree or the bundle does not have.
* ``callers``: where each command is named or launched, by kind (``KIND_RULES``).
* ``usage``: aggregate counts from local agent transcripts and histories. Only
  known command names, packaged skill names, times and counts are printed. Any
  other word is counted as ``(unrecognized)`` and never shown.

Outside ``check``, every hit is a candidate for a hand check, not a verdict: the
markdown and source scans are pattern matches. Transcript formats are internal to
Claude Code and codex, as observed in December 2026.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, NamedTuple

import click
import yaml
from pydantic import ValidationError

import cw
from cw.cli import main as cw_main
from cw.config import parse_clients_text
from cw.exceptions import CwError
from cw.models import OrchestratorConfig
from cw.skills_bundle import is_project_scoped, load_bundle, read_exclusions

# Running this file directly puts only ``scripts/`` on the path; the repo root
# makes the scanner importable under the same name the tests use.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.shell_scan import (
    MAX_NESTING,
    basename,
    is_gate_job_token,
    line_segments,
    nested_scripts,
    without_redirects,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

RETIRED: Final = ("start", "bg", "resume", "done", "watch")
ROOT_LABEL: Final = "(root)"
UNRECOGNIZED: Final = "(unrecognized)"
VARIABLE: Final = "(variable)"
NOT_FOUND: Final = "not_found"
NOT_SAMPLED: Final = "not_sampled"
_SAMPLED: Final = "sampled"
_MINUTE: Final = "%Y-%m-%dT%H:%MZ"
_MILLISECONDS: Final = 1000

# --- shell invocations ------------------------------------------------------

_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=.*", re.DOTALL)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
# The delimiter is any shell word; ``shlex`` removes its quoting.
_HEREDOC = re.compile(
    r"<<(-?)[ \t]*((?:\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"|[^\s;&|()<>'\"\\])+)"
)
# Outside double quotes: an escape, a whole single-quoted string or comment, or
# an operator. Inside them only an escape, ``$(``, ``$((`` and ``"`` matter.
_CODE_PIECE = re.compile(
    r"\\.|\$'(?:\\.|[^'\\])*'|'[^']*'|(?<![^\s;&|()<>])#[^\n]*"
    r"|\$\(\(|\$\(|\(\(|<<<|<<|.",
    re.DOTALL,
)
_QUOTED_PIECE = re.compile(r"\\.|\$\(\(|\$\(|.", re.DOTALL)
_SHELL_WORD = re.compile(r"(?:^|[\s;&|(/])(?:ba|z|da)?sh(?=\s|$)")
_KEYWORDS: Final = frozenset(
    {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "$"}
)


class _Wrapper(NamedTuple):
    """How to skip a wrapper: options that take a value, then positionals."""

    value_options: frozenset[str] = frozenset()
    positionals: int = 0


_WRAPPERS: Final = {
    "timeout": _Wrapper(frozenset({"-k", "-s", "--kill-after", "--signal"}), 1),
    "env": _Wrapper(frozenset({"-u", "--unset"})),
    "nohup": _Wrapper(),
    "time": _Wrapper(),
    "nice": _Wrapper(frozenset({"-n"})),
    "sudo": _Wrapper(frozenset({"-u"})),
    "exec": _Wrapper(),
    "xargs": _Wrapper(frozenset({"-n", "-I", "-P", "-L", "-d"})),
}
_UV_RUN: Final = _Wrapper(
    frozenset(
        {"--extra", "--with", "--python", "-p", "--project", "--directory", "--group"}
    )
)


@dataclass(frozen=True)
class Call:
    """One ``cw`` invocation: the words after ``cw`` and how it was wrapped."""

    args: tuple[str, ...]
    forms: frozenset[str]


def _nest(stack: list[str], piece: str) -> None:
    """Track the open double quotes and parentheses; ``a`` is arithmetic."""
    top = stack[-1] if stack else ""
    if piece == '"':
        if top == '"':
            stack.pop()
        else:
            stack.append(piece)
    elif top == '"' and not piece.startswith("$("):
        return  # a bare parenthesis in quotes is text
    elif piece in {"$((", "(("}:
        stack += ["a", "a"]
    elif piece in {"$(", "("}:
        stack.append("a" if piece == "(" and top == "a" else "(")
    elif piece == ")" and top in {"a", "("}:
        stack.pop()


def _skip_bodies(
    command: str, index: int, waiting: list[tuple[str, bool, bool]]
) -> tuple[str, int]:
    """Read the bodies that start at *index*: what to keep and where they end."""
    kept: list[str] = []
    while waiting and index < len(command):
        line = command[index:].split("\n", 1)[0]
        index += len(line) + 1
        word, indented, is_script = waiting[0]
        if (line.lstrip("\t") if indented else line).rstrip() == word:
            waiting.pop(0)
        elif is_script:
            kept.append(f"{line}\n")
    waiting.clear()
    return "".join(kept), index


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies, except one fed to a shell, which is a script.

    A ``<<`` in quotes, a comment or arithmetic opens nothing. One inside
    ``"$(...)"`` does, which ``shell_scan`` does not recognise.
    """
    kept: list[str] = []
    stack: list[str] = []
    waiting: list[tuple[str, bool, bool]] = []
    index = 0
    while match := (_QUOTED_PIECE if stack[-1:] == ['"'] else _CODE_PIECE).match(
        command, index
    ):
        piece, start, index = match[0], index, match.end()
        opener = piece == "<<" and stack[-1:] != ["a"]
        if opener and (heredoc := _HEREDOC.match(command, start)):
            line = command[command.rfind("\n", 0, start) + 1 : start]
            word = "".join(shlex.split(heredoc[2]))
            waiting.append((word, bool(heredoc[1]), bool(_SHELL_WORD.search(line))))
            piece, index = " ", heredoc.end()
        kept.append(piece)
        _nest(stack, piece)
        if piece == "\n" and waiting:
            body, index = _skip_bodies(command, index, waiting)
            kept.append(body)
    return "".join(kept)


def _substitutions(token: str) -> Iterator[str]:
    """The scripts inside each top-level ``$(...)`` of one token."""
    index = token.find("$(")
    while index != -1:
        depth, end = 1, index + 2
        while end < len(token) and depth:
            depth += {"(": 1, ")": -1}.get(token[end], 0)
            end += 1
        yield token[index + 2 : end - 1 if not depth else end]
        index = token.find("$(", end)


def _skip_options(tokens: Sequence[str], wrapper: _Wrapper) -> Sequence[str]:
    index = 0
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in wrapper.value_options else 1
    return tokens[index + wrapper.positionals :]


def _unwrap(tokens: Sequence[str]) -> Call | None:
    """The ``cw`` call one simple command makes, if it makes one."""
    forms: set[str] = set()
    while tokens:
        head, rest = tokens[0], tokens[1:]
        name = basename(head)
        if head in _KEYWORDS:
            tokens = rest
        elif _ASSIGNMENT.fullmatch(head):
            forms.add("env")
            tokens = rest
        elif name == "uv" and rest[:1] == ["run"]:
            forms.add("uv run")
            tokens = _skip_options(rest[1:], _UV_RUN)
        elif name in _WRAPPERS:
            forms.add(name)
            tokens = _skip_options(rest, _WRAPPERS[name])
        elif _PYTHON.fullmatch(name) and rest[:2] == ["-m", "cw"]:
            return Call(tuple(rest[2:]), frozenset({*forms, "python -m"}))
        elif name == "cw":
            if head != name:
                forms.add("absolute path")
            return Call(tuple(rest), frozenset(forms or {"direct"}))
        else:
            return None
    return None


def cw_calls(command: str, depth: int = 0) -> list[Call]:
    """Every ``cw`` invocation in *command*, nested scripts included.

    Raises ``ValueError`` when *command* cannot be tokenised. Not seen: a script
    file that calls ``cw``, a heredoc read into a variable or by python, and a
    variable that holds the binary's path.
    """
    calls: list[Call] = []
    for segment in line_segments(_strip_heredocs(command)):
        found = _unwrap(without_redirects(segment))
        if found is not None:
            calls.append(found)
        if depth >= MAX_NESTING:
            continue
        form = "gate job" if any(map(is_gate_job_token, segment)) else "nested shell"
        scripts = list(nested_scripts(segment))
        if not scripts:
            form = "substitution"
            scripts = [s for token in segment for s in _substitutions(token)]
        calls.extend(
            Call(call.args, call.forms - {"direct"} | {form})
            for script in scripts
            for call in cw_calls(script, depth + 1)
        )
    return calls


# --- the command tree and the bundle ----------------------------------------


@dataclass(frozen=True)
class Resolved:
    """How far a word list walks down the Click tree."""

    command: click.Command
    path: tuple[str, ...]
    unknown: str | None  # the first word that names no sub-command


def resolve(root: click.Command, words: Sequence[str]) -> Resolved:
    """Walk *words* from *root*, stopping at a leaf, an option or a bad name."""
    command, path = root, tuple[str, ...]()
    for word in words:
        if not isinstance(command, click.Group) or word.startswith("-"):
            break
        found = command.get_command(click.Context(command), word)
        if found is None:
            return Resolved(command, path, word)
        command, path = found, (*path, word)
    return Resolved(command, path, None)


def label(root: click.Command, args: Sequence[str]) -> str:
    """The public name of the command *args* run.

    An unknown word is never shown, only the known path before it and whether
    the word was a shell variable (a loop over command names, say).
    """
    found = resolve(root, args)
    if found.unknown is None:
        return " ".join(found.path) or ROOT_LABEL
    if not found.path and found.unknown in RETIRED:
        return f"{found.unknown} (missing)"
    reason = VARIABLE if "$" in found.unknown else UNRECOGNIZED
    return " ".join((*found.path, reason))


def command_paths(root: click.Command) -> Iterator[tuple[str, click.Command]]:
    """``(path, command)`` for every command below *root*."""
    if isinstance(root, click.Group):
        ctx = click.Context(root)
        for name in root.list_commands(ctx):
            sub = root.get_command(ctx, name)
            if sub is not None:
                yield name, sub
                yield from ((f"{name} {p}", c) for p, c in command_paths(sub))


@dataclass(frozen=True)
class Bundle:
    """Names of the packaged skills, commands and scripts."""

    source: str
    skills: frozenset[str]
    commands: frozenset[str]
    scripts: frozenset[str]

    @property
    def slash_names(self) -> frozenset[str]:
        return self.skills | self.commands


def _source_entries(repo: Path) -> Iterator[str]:
    """Bundle entries as the installer would pick them from the repo's trees."""
    claude = repo / ".claude"
    excluded = read_exclusions(repo / "scripts" / "excluded-scripts.txt")
    for path in claude.glob("skills/*/SKILL.md"):
        yield f"skills/{path.parent.name}"
    for path in claude.glob("commands/*.md"):
        if not is_project_scoped(path):
            yield f"commands/{path.name}"
    for path in (claude / "scripts").rglob("*"):
        rel = path.relative_to(claude / "scripts").as_posix()
        if path.is_file() and rel not in excluded and "__pycache__" not in rel:
            yield f"scripts/{rel}"


def read_bundle(repo: Path) -> Bundle:
    """The installed wheel's bundle, or the repo's trees when there is none."""
    packaged = load_bundle()
    if packaged is None:
        source, entries = "source tree", set(_source_entries(repo))
    else:
        source, entries = "installed wheel", {a.entry for a in packaged.assets}

    def names(kind: str) -> frozenset[str]:
        prefix = f"{kind}/"
        return frozenset(
            e.removeprefix(prefix).removesuffix(".md")
            for e in entries
            if e.startswith(prefix)
        )

    return Bundle(
        source,
        names("skills"),
        names("commands"),
        frozenset(e for e in entries if e.startswith("scripts/")),
    )


# --- cw mentions in text ----------------------------------------------------

_PLACEHOLDER: Final = "X"
_FENCE = re.compile(r"\s*(?:>\s*)*(```|~~~)")
_SPAN = re.compile(r"(?<!`)(`+)(?!`)((?:(?!\n\s*\n).)+?)(?<!`)\1(?!`)", re.DOTALL)
_CW_WORD = re.compile(r"(?<![\w/.@=-])cw (?=\S)")
_WORD = re.compile(r"[a-z][a-z0-9_-]*")
_LONG_OPTION = re.compile(r"[\[(]*(--[a-z][a-z0-9-]*)")
_OPERAND = re.compile(r"<[^<>\n]*>|\"[^\"]*\"|'[^']*'")
_END_OF_COMMAND = re.compile(r"[;|&()#`\"'\n]")
_SLASH = re.compile(r"(?<![\w/.~$}*>-])/([a-z][a-z0-9-]*)(?![\w/.:*-])")
_CLAUDE_SCRIPT = re.compile(r"(?:~|\$HOME|\$\{HOME\})/\.claude/(scripts/[\w./-]*\w)")


@dataclass(frozen=True)
class Mention:
    """``cw`` words and long options as written, up to the first non-word."""

    words: tuple[str, ...]
    options: tuple[str, ...]


def mentions(text: str) -> Iterator[Mention]:
    """Each ``cw ...`` in *text*."""
    text = text.replace("\\\n", " ")
    for match in _CW_WORD.finditer(text):
        tail = text[match.end() :].split("\n", 1)[0]
        opener = text[match.start() - 1] if match.start() else ""
        if opener in {'"', "'"}:  # pgrep -f "cw x": the quote ends the command
            tail = tail.split(opener, 1)[0]
        tail = _OPERAND.sub(_PLACEHOLDER, tail)
        tokens = _END_OF_COMMAND.split(tail, maxsplit=1)[0].split()
        words: list[str] = []
        for token in tokens:
            if not _WORD.fullmatch(token.rstrip(".,:")):
                break
            words.append(token.rstrip(".,:"))
        options = [m[1] for t in tokens if (m := _LONG_OPTION.match(t))]
        yield Mention(tuple(words), tuple(options))


@dataclass(frozen=True)
class Fence:
    """One fenced block: its language, and the line its first line is on."""

    line: int
    language: str
    lines: list[str] = field(default_factory=list)


def split_fences(markdown: str) -> tuple[str, list[Fence]]:
    """The prose with every fenced line blanked, and the fenced blocks."""
    prose: list[str] = []
    fences: list[Fence] = []
    fence: str | None = None
    for number, line in enumerate(markdown.split("\n"), start=1):
        marker = _FENCE.match(line)
        prose.append("" if fence or marker else line)
        if marker and fence in (None, marker[1]):
            if fence is None:
                language = line[marker.end() :].strip(" `~")
                fences.append(Fence(number + 1, language))
            fence = None if fence else marker[1]
        elif fence:
            fences[-1].lines.append(line)
    return "\n".join(prose), fences


def code_spans(markdown: str) -> Iterator[tuple[int, str]]:
    """``(line, text)`` of each fenced line and inline code span.

    A fenced line that ends in a backslash is joined with the next one.
    """
    prose, fences = split_fences(markdown)
    for fence in fences:
        pending: tuple[int, str] | None = None
        for number, line in enumerate(fence.lines, start=fence.line):
            start, text = pending or (number, "")
            pending = (start, text + line + "\n")
            if not line.endswith("\\"):
                yield pending
                pending = None
    for match in _SPAN.finditer(prose):
        yield prose.count("\n", 0, match.start()) + 1, " ".join(match[2].split())


# --- docs -------------------------------------------------------------------

_LINK = re.compile(r"\]\(([^)#\s]+)[^)]*\)")
# This inventory's own files name the missing commands on purpose.
_OWN_FILES: Final = ("scripts/inventory_cw_usage.py", "docs/rfc-0026-s2-*")
_GROUPS: Final = (
    ("readme", ("README.md",)),
    ("packaged", (".claude/commands/*.md", ".claude/agents/*.md")),
    ("packaged", (".claude/skills/**/*.md",)),
    ("unlinked docs", ("docs/*.md", "CLAUDE.md", "AGENTS.md")),
)


def _relative(path: Path, repo: Path) -> str:
    return path.relative_to(repo).as_posix()


def _is_own(rel: str) -> bool:
    return any(PurePosixPath(rel).full_match(p) for p in _OWN_FILES)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _doc_files(repo: Path) -> tuple[dict[str, str], list[str]]:
    """Repo-relative markdown path -> group, and README links that miss."""
    readme = repo / "README.md"
    groups = {"README.md": "readme"} if readme.is_file() else {}
    broken: list[str] = []
    for link in _LINK.findall(_read(readme)) if groups else ():
        target = repo / link
        if "://" in link:
            continue
        if target.is_dir():
            for path in sorted(target.glob("*.md")):
                groups.setdefault(_relative(path, repo), "readme-linked directory")
        elif not target.exists():
            broken.append(link)
        elif target.suffix == ".md":
            groups.setdefault(PurePosixPath(link).as_posix(), "readme-linked")
    for group, patterns in _GROUPS:
        for pattern in patterns:
            for path in sorted(repo.glob(pattern)):
                groups.setdefault(_relative(path, repo), group)
    return {rel: g for rel, g in groups.items() if not _is_own(rel)}, broken


def _option_names(command: click.Command) -> set[str]:
    names = {"--help"}
    for param in command.params:
        names.update(param.opts, param.secondary_opts)
    return names


def _text_findings(
    text: str, root: click.Command, bundle: Bundle
) -> Iterator[tuple[str, str]]:
    """``(finding kind, reference)`` for one code span."""
    for mention in mentions(text):
        found = resolve(root, mention.words)
        name = " ".join(("cw", *found.path))
        if found.unknown is not None:
            yield "unknown_commands", f"{name} {found.unknown}"
            continue
        known = _option_names(found.command)
        for option in mention.options:
            if option not in known:
                yield "unknown_options", f"{name} {option}"
    for name in _SLASH.findall(text):
        if name not in bundle.slash_names:
            yield "unpackaged_slash_commands", f"/{name}"
    for script in _CLAUDE_SCRIPT.findall(text):
        if script not in bundle.scripts:
            yield "unpackaged_scripts", script


def docs_report(repo: Path, root: click.Command, bundle: Bundle) -> dict[str, object]:
    """References in the docs that the command tree or the bundle lacks."""
    files, broken = _doc_files(repo)
    findings: dict[str, list[dict[str, object]]] = {
        "unknown_commands": [],
        "unknown_options": [],
        "unpackaged_slash_commands": [],
        "unpackaged_scripts": [],
    }
    checked = 0
    for rel, group in files.items():
        for line, text in sorted(code_spans(_read(repo / rel))):
            checked += sum(1 for _ in mentions(text))
            for kind, ref in _text_findings(text, root, bundle):
                findings[kind].append(
                    {"ref": ref, "file": rel, "line": line, "group": group}
                )
    paths = dict(command_paths(root))
    return {
        "command_paths": len(paths),
        "command_leaves": sum(not isinstance(c, click.Group) for c in paths.values()),
        "retired_and_missing": [n for n in RETIRED if resolve(root, [n]).unknown],
        "packaged_skills": sorted(bundle.skills),
        "packaged_commands": sorted(bundle.commands),
        "files_scanned": dict(Counter(files.values())),
        "cw_mentions_checked": checked,
        "broken_readme_links": broken,
        **findings,
    }


# --- check ------------------------------------------------------------------

# Pages a new operator follows: links, commands, packaged names and examples.
STRICT_PAGES: Final = (
    "README.md",
    "docs/work-one-issue.md",
    "docs/recipes.md",
    "docs/command-reference.md",
    "docs/INSTALL.md",
)
# Reference pages they link: links and commands only.
LINKED_PAGES: Final = (
    "docs/dispatch-runbook.md",
    "config/CONFIG_REFERENCE.md",
    "docs/session-disposition.md",
    "docs/operator-channel.md",
    "docs/headless-contract.md",
    "ARCHITECTURE.md",
    "docs/README.md",
    "docs/how-cw-splits-a-ticket.md",
    "CONTRIBUTING.md",
)
# Exact references that are right as written. Never add a real stale command.
_ACCEPTED: Final = frozenset(
    {
        # "cw" as the subject of a sentence, between two code spans
        "cw can",
        "cw deployment",
        "cw does",
        "cw forwards",
        "cw itself",
        "cw never",
        # the text says that this option was removed
        "cw dev-queue add --timeout",
        # an option of the group's sub-commands, written `converge ... --loop-backend`
        "cw review converge --loop-backend",
        "/ship-it",  # each repository supplies its own
        "/orchestrate-plan",  # the operator supplies it; the page says so
        "/proc",  # a path
        "scripts/utils",  # a directory of packaged scripts
    }
)
_LINK_TARGET = re.compile(r"\]\(([^)\s]+)[^)]*\)")
_HEADING = re.compile(r"^#{1,6} (.+)$", re.MULTILINE)
_UNRECOGNIZED_SHAPE: Final = "unrecognized shape"


def heading_anchor(heading: str) -> str:
    """The anchor GitHub gives the first *heading* with this text."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def heading_anchors(markdown: str) -> set[str]:
    """Every heading anchor in *markdown*; a repeated one gets ``-1``, ``-2``."""
    seen: Counter[str] = Counter()
    anchors: set[str] = set()
    for heading in _HEADING.findall(split_fences(markdown)[0]):
        anchor = heading_anchor(heading)
        anchors.add(f"{anchor}-{seen[anchor]}" if seen[anchor] else anchor)
        seen[anchor] += 1
    return anchors


def _broken_links(page: Path, markdown: str) -> Iterator[tuple[int, str]]:
    """``(line, target)`` of each local link that misses its file or heading."""
    prose = _SPAN.sub(lambda m: re.sub(r"[^\n]", "x", m[0]), split_fences(markdown)[0])
    for match in _LINK_TARGET.finditer(prose):
        path, _, anchor = match[1].partition("#")
        if "://" in path:
            continue
        linked = page.parent / path if path else page
        if not linked.exists() or (
            anchor
            and linked.suffix == ".md"
            and anchor not in heading_anchors(_read(linked))
        ):
            yield prose.count("\n", 0, match.start()) + 1, match[1]


def _yaml_error(text: str) -> str | None:
    """Why cw would refuse this YAML example, read with cw's own validators."""
    try:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            return _UNRECOGNIZED_SHAPE
        if "clients" in data:
            parse_clients_text(text, Path("clients.yaml"))
        elif data.keys() <= OrchestratorConfig.model_fields.keys():
            OrchestratorConfig.model_validate(data)
        elif "pr" not in data:
            return _UNRECOGNIZED_SHAPE
        elif not isinstance(data["pr"], dict) or not isinstance(
            data["pr"].get("auto_merge"), bool
        ):
            return "pr.auto_merge is not a boolean"
    except yaml.YAMLError:
        return "not valid YAML"
    except (CwError, ValidationError) as exc:
        return str(exc)
    return None


def _json_error(text: str, root: click.Command) -> str | None:
    """Why this JSON example is wrong: its syntax, or a ``cw`` server argv."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "not valid JSON"
    for command, *args in _json_servers(data):
        if command != "cw":
            continue
        found = resolve(root, args)
        if found.unknown is not None:
            return " ".join(("unknown command cw", *found.path, found.unknown))
        known = _option_names(found.command)
        for arg in args:
            option = arg.partition("=")[0]
            if option.startswith("--") and option not in known:
                return " ".join(("unknown option cw", *found.path, option))
    return None


def _example_error(fence: Fence, root: click.Command) -> str | None:
    text = textwrap.dedent("\n".join(fence.lines))
    if fence.language == "yaml":
        return _yaml_error(text)
    return _json_error(text, root) if fence.language == "json" else None


def check_report(
    repo: Path, root: click.Command, bundle: Bundle
) -> dict[str, list[object]]:
    """What the operator pages get wrong; every list is empty when they are right."""
    report: dict[str, list[object]] = {
        "missing_pages": [],
        "broken_links": [],
        "unknown_commands": [],
        "unknown_options": [],
        "unpackaged": [],
        "bad_examples": [],
    }
    for rel in (*STRICT_PAGES, *LINKED_PAGES):
        page, strict = repo / rel, rel in STRICT_PAGES
        if not page.is_file():
            report["missing_pages"].append(rel)
            continue
        markdown = _read(page)
        found = [("broken_links", *link) for link in _broken_links(page, markdown)]
        for line, text in sorted(code_spans(markdown)):
            for kind, ref in _text_findings(text, root, bundle):
                packaging = kind not in report
                if ref in _ACCEPTED or (packaging and not strict):
                    continue
                found.append(("unpackaged" if packaging else kind, line, ref))
        found += [
            ("bad_examples", fence.line, error)
            for fence in (split_fences(markdown)[1] if strict else ())
            if (error := _example_error(fence, root))
        ]
        for kind, line, ref in found:
            report[kind].append({"ref": ref, "file": rel, "line": line})
    return report


# --- callers ----------------------------------------------------------------

# First match wins. ``source`` is any other shipped or repo code. Not scanned:
# tests/, CHANGELOG.md and the historical docs (rfcs, adr, spikes, superpowers).
KIND_RULES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("skill", (".claude/**/*.md", ".claude/**/*.py", ".claude/**/*.sh")),
    ("hook", ("src/cw/spawn_hooks.py", ".pre-commit-config.yaml")),
    ("ci", (".github/**/*.yml", ".github/**/*.yaml", ".github/**/*.sh")),
    (
        "service",
        (
            "src/cw/watchdog.py",
            "src/cw/dispatch_supervisor.py",
            "src/cw/onboarding.py",
            "src/cw/orchestrator_session.py",
            "config/*.example",
        ),
    ),
    (
        "recovery",
        (
            "docs/dispatch-runbook.md",
            "docs/operator-review-recovery.md",
            "docs/session-disposition.md",
            "src/cw/reconcile/**/*.py",
            "src/cw/dev_queue/**/*.py",
        ),
    ),
    ("docs", ("*.md", "docs/*.md", "config/*.md", "src/cw/data/*.md")),
    ("source", ("src/cw/**/*.py", "scripts/*.py", "scripts/*.sh")),
)
_NOT_SCANNED: Final = ("CHANGELOG.md",)
# Claude Code's own worktrees: whole copies of the repo, under ``.claude``.
_NESTED_CHECKOUTS: Final = ".claude/worktrees/"
_CW_NAME = re.compile(r"_?cw(?:_(?:path|bin|exe|executable|cmd))?")
_CONSTANT_NAME = re.compile(r"_?[A-Z][A-Z0-9_]+")
_LAUNCHD_ARGV = re.compile(r"<string>cw</string>((?:\s*<string>[^<]*</string>)*)")
_STRING_TAG = re.compile(r"<string>([^<]*)</string>")
_EXEC_START = re.compile(r"ExecStart=\S*?\bcw ")
_RECIPE_BUILDER: Final = "dev_queue_command"
_RECIPE_GROUP: Final = "dev-queue"
_CLI_RUNNER: Final = "run_cw_cli"  # (worktree, args after ``cw``)
_DYNAMIC: Final = "\0"  # an argv element whose value is not in the source


@dataclass
class _Sites:
    """Where the source launches or names a command."""

    argv: list[tuple[int, list[str]]] = field(default_factory=list)
    recipes: list[tuple[int, list[str]]] = field(default_factory=list)
    texts: list[tuple[int, str]] = field(default_factory=list)


def _service_text(text: str) -> str:
    """*text* with systemd and launchd command lines rewritten as ``cw ...``."""
    text = _EXEC_START.sub("ExecStart= cw ", text)
    return _LAUNCHD_ARGV.sub(
        lambda m: " cw " + " ".join(_STRING_TAG.findall(m[1])), text
    )


def _constants(trees: Iterable[ast.Module]) -> dict[str, str]:
    """Upper-case module constants bound to a plain string, across the package."""
    found: dict[str, str] = {}
    for tree in trees:
        for node in tree.body:
            if isinstance(node, ast.Assign):
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if (
                isinstance(target, ast.Name)
                and _CONSTANT_NAME.fullmatch(target.id)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                found[target.id] = value.value
    return found


class _SourceVisitor(ast.NodeVisitor):
    """Collect argv lists, MCP server dicts, recipes and runtime strings."""

    def __init__(self, constants: dict[str, str]) -> None:
        self.constants = constants
        self.sites = _Sites()

    def _word(self, node: ast.expr) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            if _CW_NAME.fullmatch(node.id):
                return "cw"
            return self.constants.get(node.id, _DYNAMIC)
        return _DYNAMIC

    def _argv(self, line: int, words: list[str]) -> None:
        if words[1:3] == ["-m", "cw"]:
            words = words[2:]
        if words[:1] == ["cw"]:
            self.sites.argv.append((line, words[1:]))

    def visit_Expr(self, node: ast.Expr) -> None:  # a docstring is not a caller
        if not isinstance(node.value, ast.Constant):
            self.generic_visit(node)

    def visit_List(self, node: ast.List) -> None:
        self._argv(node.lineno, [self._word(e) for e in node.elts])
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        items = {
            k.value: v
            for k, v in zip(node.keys, node.values, strict=True)
            if isinstance(k, ast.Constant)
        }
        command, args = items.get("command"), items.get("args")
        if command is not None and isinstance(args, ast.List):
            words = [self._word(command), *(self._word(e) for e in args.elts)]
            self._argv(node.lineno, words)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == _RECIPE_BUILDER:
            verb = self._word(node.args[0]) if node.args else _DYNAMIC
            self.sites.recipes.append((node.lineno, [_RECIPE_GROUP, verb]))
        match node:
            case ast.Call(
                func=ast.Name(id=name), args=[_, ast.List(elts=elements)]
            ) if name == _CLI_RUNNER:
                self._argv(node.lineno, ["cw", *map(self._word, elements)])
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.sites.texts.append((node.lineno, node.value))

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        parts: list[str] = []
        for part in node.values:
            inner = part.value if isinstance(part, ast.FormattedValue) else part
            word = self._word(inner)
            parts.append(_PLACEHOLDER if word == _DYNAMIC else word)
            if isinstance(part, ast.FormattedValue):
                self.visit(inner)
        self.sites.texts.append((node.lineno, "".join(parts)))


def _json_servers(value: object) -> Iterator[list[str]]:
    """argv of every ``{"command": ..., "args": [...]}`` object in *value*."""
    if isinstance(value, dict):
        args = value.get("args")
        if isinstance(value.get("command"), str) and isinstance(args, list):
            yield [value["command"], *map(str, args)]
        for child in value.values():
            yield from _json_servers(child)
    elif isinstance(value, list):
        for child in value:
            yield from _json_servers(child)


def _file_sites(rel: str, text: str, constants: dict[str, str]) -> _Sites:
    if rel.endswith(".py"):
        visitor = _SourceVisitor(constants)
        visitor.visit(ast.parse(text))
        return visitor.sites
    if rel.endswith(".md"):
        return _Sites(texts=list(code_spans(text)))
    if rel.endswith(".example"):
        servers = _json_servers(json.loads(text))
        return _Sites(argv=[(1, s[1:]) for s in servers if basename(s[0]) == "cw"])
    lines = enumerate(text.split("\n"), start=1)
    return _Sites(texts=[(n, s) for n, s in lines if not s.lstrip().startswith("#")])


def _caller_files(repo: Path) -> dict[str, str]:
    """Repo-relative path -> caller kind."""
    kinds: dict[str, str] = {}
    for kind, patterns in KIND_RULES:
        for pattern in patterns:
            for path in sorted(repo.glob(pattern)):
                rel = _relative(path, repo)
                skipped = rel in _NOT_SCANNED or rel.startswith(_NESTED_CHECKOUTS)
                if path.is_file() and not skipped and not _is_own(rel):
                    kinds.setdefault(rel, kind)
    return kinds


def _named_command(root: click.Command, words: Sequence[str]) -> str | None:
    """The leaf or missing command *words* name; a bare group is not a caller."""
    found = resolve(root, words)
    if found.unknown is None and isinstance(found.command, click.Group):
        return None
    name = label(root, words)
    return None if name.endswith((UNRECOGNIZED, VARIABLE)) else name


def _site_commands(
    root: click.Command, sites: _Sites, kind: str
) -> Iterator[tuple[int, str, str | None]]:
    """``(line, kind, command)``; the command is None when it is dynamic."""
    for line, words in sites.argv:
        name = _named_command(root, words)
        if name is not None:
            yield line, kind, name
        elif _DYNAMIC in words:
            yield line, kind, None
    for line, words in sites.recipes:
        yield line, "recovery", _named_command(root, words)
    for line, text in sites.texts:
        for mention in mentions(_service_text(text)):
            name = _named_command(root, mention.words)
            if name is not None:
                yield line, kind, name


def callers_report(repo: Path, root: click.Command) -> dict[str, object]:
    """Where each leaf or missing command is named or launched, by caller kind."""
    kinds = _caller_files(repo)
    sources = {rel: _read(repo / rel) for rel in kinds}
    constants = _constants(ast.parse(t) for r, t in sources.items() if r[-3:] == ".py")
    commands: defaultdict[str, defaultdict[str, set[tuple[str, int]]]] = defaultdict(
        lambda: defaultdict(set)
    )
    dynamic: set[tuple[str, int]] = set()
    for rel, kind in kinds.items():
        sites = _file_sites(rel, sources[rel], constants)
        for line, site_kind, name in _site_commands(root, sites, kind):
            target = dynamic if name is None else commands[name][site_kind]
            target.add((rel, line))

    def listed(places: set[tuple[str, int]]) -> list[str]:
        return [f"{rel}:{line}" for rel, line in sorted(places)]

    leaves = [p for p, c in command_paths(root) if not isinstance(c, click.Group)]
    return {
        "files_scanned": dict(Counter(kinds.values())),
        "kind_rules": {kind: list(patterns) for kind, patterns in KIND_RULES},
        "commands": {
            name: {kind: listed(p) for kind, p in sorted(by_kind.items())}
            for name, by_kind in sorted(commands.items())
        },
        "without_caller": [p for p in leaves if p not in commands],
        "docs_only": [p for p in leaves if set(commands.get(p, ())) == {"docs"}],
        "dynamic_argv": listed(dynamic),
    }


# --- usage ------------------------------------------------------------------

# Where cw puts dispatch worktrees, by default and beside a client's repo.
_WORKTREE_MARKS: Final = ("/.cw/wt/", "/.worktrees/")
_COMMAND_NAME = re.compile(r"<command-name>/?([\w:-]+)</command-name>")
_TYPED_COMMAND = re.compile(r"\s*[/$]([a-z][\w:-]*)")
_JS_STRING = r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)"
# A codex ``exec`` body names the shell tool directly, or evals a stored helper.
_JS_COMMAND = re.compile(
    r"(?:[\"']?\bcmd[\"']?\s*:\s*|\beval\(load\([^()]*\)\)\(\s*)" + _JS_STRING,
    re.DOTALL,
)
_JS_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_JS_ESCAPED: Final = {"n": "\n", "t": "\t", "r": "\r"}
_JS_SHELL_MARKS: Final = ("exec_command", "eval(load(")


@dataclass(frozen=True)
class Window:
    """``[since, until)``; either end may be open."""

    since: datetime | None = None
    until: datetime | None = None

    def holds(self, when: datetime) -> bool:
        return (self.since is None or when >= self.since) and (
            self.until is None or when < self.until
        )


def parse_time(text: str) -> datetime:
    """An ISO 8601 time; one without a zone is read as UTC."""
    when = datetime.fromisoformat(text)
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _minute(when: datetime | None) -> str | None:
    return None if when is None else when.strftime(_MINUTE)


@dataclass
class _Tally:
    """What every windowed reader counts."""

    window: Window
    files: int = 0
    unreadable: int = 0
    skipped: int = 0
    records: int = 0
    first: datetime | None = None
    last: datetime | None = None

    def json_lines(self, path: Path) -> Iterator[dict[str, object]]:
        self.files += 1
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        record = None
                    if isinstance(record, dict):
                        yield record
                    else:
                        self.skipped += 1
        except OSError:
            self.unreadable += 1

    def admit(self, when: datetime) -> bool:
        """Count a record at *when*, if the window holds it."""
        if not self.window.holds(when):
            return False
        self.records += 1
        self.first = when if self.first is None else min(self.first, when)
        self.last = when if self.last is None else max(self.last, when)
        return True

    def report(self) -> dict[str, object]:
        return {
            "status": _SAMPLED,
            "files": self.files,
            "unreadable_files": self.unreadable,
            "skipped_lines": self.skipped,
            "records": self.records,
            "first": _minute(self.first),
            "last": _minute(self.last),
        }


@dataclass(frozen=True)
class _ShellCall:
    """One shell tool call found in a transcript."""

    call_id: str
    command: str
    session: Path
    lane: str


@dataclass(frozen=True)
class _CommandCounts:
    """Aggregates over shell calls; nothing here holds a raw word."""

    calls: Counter[str]
    sessions: dict[str, set[Path]]
    forms: Counter[str]
    outcomes: dict[str, Counter[str]]
    lanes: dict[str, Counter[str]]
    unparsed: int
    mention_only: int  # calls that name a cw command but were not seen to run one


def _count_calls(
    root: click.Command, shell_calls: Iterable[_ShellCall], errors: dict[str, bool]
) -> _CommandCounts:
    calls: Counter[str] = Counter()
    forms: Counter[str] = Counter()
    sessions: defaultdict[str, set[Path]] = defaultdict(set)
    outcomes: defaultdict[str, Counter[str]] = defaultdict(Counter)
    lanes: defaultdict[str, Counter[str]] = defaultdict(Counter)
    unparsed = mention_only = 0
    for shell_call in shell_calls:
        try:
            found = cw_calls(shell_call.command)
        except ValueError:
            unparsed += 1
            continue
        mention_only += not found and _CW_WORD.search(shell_call.command) is not None
        is_error = errors.get(shell_call.call_id)
        outcome = (
            "no_result"
            if is_error is None
            else ("call_errored" if is_error else "call_ok")
        )
        for call in found:
            name = label(root, call.args)
            calls[name] += 1
            forms.update(call.forms)
            sessions[name].add(shell_call.session)
            outcomes[name][outcome] += 1
            lanes[shell_call.lane][name] += 1
    return _CommandCounts(
        calls, sessions, forms, outcomes, lanes, unparsed, mention_only
    )


def _ranked(counts: Counter[str]) -> dict[str, int]:
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _blocks(record: dict[str, object]) -> list[dict[str, object]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _record_time(record: dict[str, object]) -> datetime | None:
    stamp = record.get("timestamp")
    try:
        return parse_time(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return None


def _claude_lane(path: Path, record: dict[str, object]) -> str:
    in_worktree = any(mark in f"{record.get('cwd')}/" for mark in _WORKTREE_MARKS)
    is_subagent = "subagents" in path.parts
    if in_worktree:
        return "worker subagent" if is_subagent else "worker"
    return "subagent" if is_subagent else "main"


class _ClaudeReader:
    """Reads Claude Code transcripts.

    Newer transcripts carry a second, undated copy of each message, so a call
    is taken from its dated copy and an id seen only undated is reported apart.
    """

    def __init__(self, bundle: Bundle, window: Window) -> None:
        self.bundle = bundle
        self.tally = _Tally(window)
        self.shell: dict[str, _ShellCall] = {}
        self.errors: dict[str, bool] = {}
        self.dated: set[str] = set()
        self.undated: set[str] = set()
        self.skills: dict[str, str] = {}
        self.typed: dict[str, str] = {}
        self.lane_files: defaultdict[str, set[Path]] = defaultdict(set)

    def read(self, path: Path) -> None:
        for record in self.tally.json_lines(path):
            when = _record_time(record)
            uses = [b for b in _blocks(record) if b.get("type") == "tool_use"]
            bash_ids = {str(b.get("id")) for b in uses if b.get("name") == "Bash"}
            if when is None:
                self.undated |= bash_ids
                continue
            self.dated |= bash_ids
            if self.tally.admit(when):
                self._take(path, record, uses)

    def _take(
        self, path: Path, record: dict[str, object], uses: list[dict[str, object]]
    ) -> None:
        lane = _claude_lane(path, record)
        self.lane_files[lane].add(path)
        for block in uses:
            call_id, tool_input = str(block.get("id")), block.get("input")
            if not isinstance(tool_input, dict):
                continue
            if block.get("name") == "Bash":
                call = _ShellCall(
                    call_id, str(tool_input.get("command", "")), path, lane
                )
                self.shell.setdefault(call_id, call)
            elif block.get("name") == "Skill":
                self.skills.setdefault(call_id, str(tool_input.get("skill")))
        for block in _blocks(record):
            if block.get("type") == "tool_result":
                self.errors[str(block.get("tool_use_id"))] = (
                    block.get("is_error") is True
                )
        message = record.get("message")
        text = message.get("content") if isinstance(message, dict) else None
        if isinstance(text, str) and (match := _COMMAND_NAME.search(text)):
            self.typed.setdefault(str(record.get("uuid")), match[1])

    def report(self, root: click.Command) -> dict[str, object]:
        counts = _count_calls(root, self.shell.values(), self.errors)
        known = self.bundle.slash_names
        skills = Counter(s for s in self.skills.values() if s in known)
        return {
            **self.tally.report(),
            "files_in_window": len(set().union(*self.lane_files.values())),
            "shell_calls": len(self.shell),
            "undated_calls": len(self.undated - self.dated),
            "unparsed": counts.unparsed,
            "mention_only_calls": counts.mention_only,
            "wrapper_forms": _ranked(counts.forms),
            "commands": {
                name: {
                    "calls": calls,
                    "sessions": len(counts.sessions[name]),
                    **{
                        key: counts.outcomes[name][key]
                        for key in ("call_ok", "call_errored", "no_result")
                    },
                }
                for name, calls in _ranked(counts.calls).items()
            },
            "lanes": {
                lane: {"files": len(files), "commands": _ranked(counts.lanes[lane])}
                for lane, files in sorted(self.lane_files.items())
            },
            "skill_calls": _ranked(skills),
            "skill_calls_other": len(self.skills) - skills.total(),
            "typed_slash": _ranked(
                Counter(t for t in self.typed.values() if t in known)
            ),
        }


def _js_text(literal: str) -> str:
    return _JS_ESCAPE.sub(lambda m: _JS_ESCAPED.get(m[1], m[1]), literal[1:-1])


def _codex_commands(payload: dict[str, object]) -> list[str] | None:
    """Shell commands in one codex call; None when it hides one."""
    if payload.get("type") == "custom_tool_call":
        source = str(payload.get("input"))
        found = [_js_text(m[1]) for m in _JS_COMMAND.finditer(source)]
        if not found and any(mark in source for mark in _JS_SHELL_MARKS):
            return None
        return found
    try:
        arguments = json.loads(str(payload.get("arguments")))
    except json.JSONDecodeError:
        return None
    if not isinstance(arguments, dict):
        return []
    command = arguments.get("command", arguments.get("cmd"))
    if isinstance(command, list):  # ["bash", "-lc", script]
        return [str(command[-1])] if command else []
    return [command] if isinstance(command, str) else []


def _codex_report(
    root: click.Command, paths: Iterable[Path], window: Window
) -> dict[str, object]:
    tally = _Tally(window)
    shell: dict[str, _ShellCall] = {}
    unextracted: set[str] = set()
    for path in paths:
        for record in tally.json_lines(path):
            when, payload = _record_time(record), record.get("payload")
            if when is None or not tally.admit(when) or not isinstance(payload, dict):
                continue
            if payload.get("type") not in {"custom_tool_call", "function_call"}:
                continue
            call_id = str(payload.get("call_id"))
            commands = _codex_commands(payload)
            if commands is None:
                unextracted.add(call_id)
            for index, command in enumerate(commands or ()):
                key = f"{call_id}#{index}"
                shell.setdefault(key, _ShellCall(key, command, path, "main"))
    counts = _count_calls(root, shell.values(), {})
    return {
        **tally.report(),
        "shell_calls": len(shell),
        "unextracted": len(unextracted),
        "unparsed": counts.unparsed,
        "mention_only_calls": counts.mention_only,
        "wrapper_forms": _ranked(counts.forms),
        "commands": {
            name: {"calls": calls, "sessions": len(counts.sessions[name])}
            for name, calls in _ranked(counts.calls).items()
        },
    }


def _history_report(
    path: Path, window: Window, bundle: Bundle, text_key: str, time_key: str, unit: int
) -> dict[str, object]:
    """Typed prompts that open with a packaged command or skill name."""
    if not path.is_file():
        return {"status": NOT_FOUND}
    tally = _Tally(window)
    typed: Counter[str] = Counter()
    for record in tally.json_lines(path):
        stamp = record.get(time_key)
        if not isinstance(stamp, int | float):
            tally.skipped += 1
            continue
        if not tally.admit(datetime.fromtimestamp(stamp / unit, UTC)):
            continue
        match = _TYPED_COMMAND.match(str(record.get(text_key)))
        if match and match[1] in bundle.slash_names:
            typed[match[1]] += 1
    return {**tally.report(), "typed_slash": _ranked(typed)}


def _shell_history_report(home: Path, root: click.Command) -> dict[str, object]:
    """Interactive shell history: undated, so the window cannot apply."""
    files = [p for n in (".bash_history", ".zsh_history") if (p := home / n).is_file()]
    if not files:
        return {"status": NOT_FOUND}
    # zsh's ": <time>:0;" prefix is a no-op command, so it needs no stripping.
    lines = [line for path in files for line in _read(path).split("\n")]
    shell = [_ShellCall(str(n), s, home, "main") for n, s in enumerate(lines)]
    counts = _count_calls(root, shell, {})
    return {
        "status": _SAMPLED,
        "windowed": False,
        "files": len(files),
        "unparsed": counts.unparsed,
        "commands": _ranked(counts.calls),
    }


# Installed units, agents and hooks that may start cw outside any session.
_HOST_CALLERS: Final = {
    "systemd user units": (".config/systemd/user/*.service",),
    "launchd agents": ("Library/LaunchAgents/*.plist",),
    "claude settings": (".claude/settings.json", ".claude/settings.local.json"),
    "codex hooks": (".codex/hooks.json",),
}


def _host_callers(home: Path, root: click.Command) -> dict[str, object]:
    report: dict[str, object] = {}
    for source, patterns in _HOST_CALLERS.items():
        files = [p for pattern in patterns for p in sorted(home.glob(pattern))]
        found = Counter(
            name
            for path in files
            for mention in mentions(_service_text(_read(path)))
            if (name := _named_command(root, mention.words)) is not None
        )
        report[source] = (
            {"files": len(files), "commands": _ranked(found)}
            if files
            else {"status": NOT_FOUND}
        )
    # Reading a crontab means running crontab(1), and this script runs nothing.
    report["cron"] = {"status": NOT_SAMPLED}
    return report


def usage_report(
    home: Path, root: click.Command, bundle: Bundle, window: Window
) -> dict[str, object]:
    """Aggregate usage per source. An absent source is never reported as zero."""
    sources: dict[str, dict[str, object]] = {}
    reader = _ClaudeReader(bundle, window)
    transcripts = sorted((home / ".claude" / "projects").rglob("*.jsonl"))
    for path in transcripts:
        reader.read(path)
    sources["claude"] = reader.report(root) if transcripts else {"status": NOT_FOUND}
    rollouts = [
        path
        for name in ("sessions", "archived_sessions")
        for path in sorted((home / ".codex" / name).rglob("*.jsonl"))
    ]
    sources["codex"] = (
        _codex_report(root, rollouts, window) if rollouts else {"status": NOT_FOUND}
    )
    sources["claude history"] = _history_report(
        home / ".claude" / "history.jsonl",
        window,
        bundle,
        "display",
        "timestamp",
        _MILLISECONDS,
    )
    sources["codex history"] = _history_report(
        home / ".codex" / "history.jsonl", window, bundle, "text", "ts", 1
    )
    sources["shell history"] = _shell_history_report(home, root)
    has_opencode = (home / ".local" / "share" / "opencode").exists()
    sources["opencode"] = {"status": NOT_SAMPLED if has_opencode else NOT_FOUND}
    return {
        "since": _minute(window.since),
        "until": _minute(window.until),
        "sources": sources,
        "host_callers": _host_callers(home, root),
    }


# --- command line -----------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1]
    )
    commands = parser.add_subparsers(dest="report", required=True)
    repo_default = argparse.SUPPRESS
    for name in ("check", "docs", "callers"):
        sub = commands.add_parser(name)
        sub.add_argument("--repo", type=Path, default=repo_default)
    usage = commands.add_parser("usage")
    usage.add_argument("--home", type=Path, default=Path.home())
    usage.add_argument("--since", type=parse_time)
    usage.add_argument("--until", type=parse_time)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Print the requested report as one JSON object; ``check`` can fail."""
    args = build_parser().parse_args(argv)
    repo = args.repo.resolve()
    bundle = read_bundle(repo)
    reports: dict[str, Callable[[], Mapping[str, object]]] = {
        "check": lambda: check_report(repo, cw_main, bundle),
        "docs": lambda: docs_report(repo, cw_main, bundle),
        "callers": lambda: callers_report(repo, cw_main),
        "usage": lambda: usage_report(
            args.home.expanduser(), cw_main, bundle, Window(args.since, args.until)
        ),
    }
    found = reports[args.report]()
    installed = "site-packages" in Path(cw.__file__).parts
    report = {
        "cw_version": cw.__version__,
        "command_tree": "installed" if installed else "source tree",
        "bundle": bundle.source,
        **found,
    }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return int(args.report == "check" and any(found.values()))


if __name__ == "__main__":
    raise SystemExit(main())
