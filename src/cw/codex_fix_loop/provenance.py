"""The provenance record a preserved refusal carries (RFC 0024 D-I3, #4248).

Every refusal :func:`cw.codex_fix_loop.cycle_restore.preserve_and_reset` pins
under ``refs/cw/refused-cycles/`` embeds one versioned record in the pinned
commit's message: the sentinel on the subject line, then the record as one line
of canonical JSON. The record is part of the commit object, so it travels with
the ref and cannot drift from the edits it describes; the ``codex_fix.cycle_
preserved`` event only mirrors a few of its fields and is pruned with the inbox.

:func:`read_provenance` reads a ref back as one of three outcomes: a valid
record, a legacy ref (a plain ``git stash create`` message, written before this
module existed), or a malformed one (anything that carries the sentinel but is
not a record that matches its own tree). It never raises. The one automatic
reader is the codex IMPL restore (:mod:`cw.codex_impl._reapply`, RFC 0024 I2,
#4252), which asks here before re-applying a ref's edits.

Diagnostics are redacted (secret-looking lines withheld first, then the text
redacted and capped) before they reach a record, through the one constructor
:func:`refusal_record`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from cw._git import git_output
from cw.exceptions import CwError
from cw.review_convergence import resolve_loop_diff_base
from cw.stage_verification.impl_block import RefusalKind
from cw.stage_verification.posted_text import redact_and_cap, withhold_secret_lines

if TYPE_CHECKING:
    from pathlib import Path

PROVENANCE_SENTINEL: Final = "cw-refused-cycle-provenance v1"
# `git stash create <message>` prefixes the message with "On <branch>: "; a
# commit written through `commit-tree` carries the sentinel bare.
_SUBJECT: Final = re.compile(rf"^(?:On .+?: )?{re.escape(PROVENANCE_SENTINEL)}$")

# The sentinel line, then the one canonical-JSON record line.
_MESSAGE_LINES: Final = 2
_STRICT = ConfigDict(extra="forbid", frozen=True, strict=True)


class RefusalRecord(BaseModel):
    """One refusal: its kind, blocker reason and redacted diagnostics."""

    model_config = _STRICT

    kind: RefusalKind
    reason: str
    diagnostics: str


class RepairRecord(BaseModel):
    """Whether the RFC 0024 gate repair turn ran, and how it ended."""

    model_config = _STRICT

    attempted: bool = False
    outcome: str | None = None


class RefusedProvenance(BaseModel):
    """The record embedded in a preserved refusal's commit message."""

    model_config = _STRICT

    version: Literal[1]
    repository: str | None
    client: str
    ticket: str
    stage: Literal["impl", "fix"]
    source_head: str
    base: str
    plan_digest: str | None
    fence: tuple[str, ...] | None
    manifest: tuple[str, ...]
    refusal: RefusalRecord
    first_refusal: RefusalRecord | None
    repair: RepairRecord
    #: The refusal's kind after any repair turn; ``None`` is not restorable.
    final_kind: RefusalKind | None = None
    #: The default-branch commit the attempt was merging; ``None``: no merge.
    merge_head: str | None = None


@dataclass(frozen=True)
class ProvenanceSeed:
    """What a caller knows about a refusal; cw adds the git facts at pin time."""

    stage: Literal["impl", "fix"]
    base: str
    plan_digest: str | None
    fence: frozenset[str] | None
    kind: RefusalKind
    diagnostics: str
    first_refusal: RefusalRecord | None = None
    repair: RepairRecord = field(default_factory=RepairRecord)
    final_kind: RefusalKind | None = None
    merge_head: str | None = None


@dataclass(frozen=True)
class ValidProvenance:
    """A ref whose message holds a record that matches its own tree."""

    record: RefusedProvenance


@dataclass(frozen=True)
class LegacyProvenance:
    """A ref written without a record (a plain ``git stash create`` message)."""


@dataclass(frozen=True)
class MalformedProvenance:
    """A ref that carries the sentinel but not a record that matches its tree."""

    why: str


ProvenanceRead = ValidProvenance | LegacyProvenance | MalformedProvenance


def refusal_record(kind: RefusalKind, reason: str, diagnostics: str) -> RefusalRecord:
    """The one constructor of a :class:`RefusalRecord`: diagnostics are redacted."""
    safe = redact_and_cap(withhold_secret_lines(diagnostics))
    return RefusalRecord(kind=kind, reason=reason, diagnostics=safe)


def digest_plan_text(text: str | None) -> str | None:
    """The sha256 of *text*'s UTF-8 bytes; ``None`` for no plan."""
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def manifest_of(worktree: Path, rev: str) -> tuple[str, ...]:
    """The sorted paths *rev*'s tree differs from ``rev^1`` in, both sides of a rename.

    ``rev^1`` is the ``HEAD`` the stash was made on, so the manifest stays true
    after ``HEAD`` moves. The writer and the reader share this, so a record is
    checked against the stash tree it rode in on and never against a dirty-path
    list.
    """
    out = git_output(
        ["diff", "--name-only", "--no-renames", "-z", f"{rev}^1", rev],
        cwd=worktree,
        errors="replace",
    )
    return tuple(sorted(path for path in out.split("\0") if path))


def build_record(
    seed: ProvenanceSeed,
    *,
    repository: str | None,
    client: str,
    ticket: str,
    reason: str,
    source_head: str,
    manifest: tuple[str, ...],
) -> RefusedProvenance:
    """The record for *seed* and the git facts known when the edits are pinned."""
    return RefusedProvenance(
        version=1,
        repository=repository,
        client=client,
        ticket=ticket,
        stage=seed.stage,
        source_head=source_head,
        base=seed.base,
        plan_digest=seed.plan_digest,
        fence=None if seed.fence is None else tuple(sorted(seed.fence)),
        manifest=manifest,
        refusal=refusal_record(seed.kind, reason, seed.diagnostics),
        first_refusal=seed.first_refusal,
        repair=seed.repair,
        final_kind=seed.final_kind,
        merge_head=seed.merge_head,
    )


def canonical_record(record: RefusedProvenance) -> str:
    """*record* as canonical JSON: sorted keys, no whitespace, ASCII only."""
    return json.dumps(
        record.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def encode_message(record: RefusedProvenance) -> str:
    """The commit message: the sentinel, a newline, the canonical JSON."""
    return f"{PROVENANCE_SENTINEL}\n{canonical_record(record)}"


def provenance_sha256(record: RefusedProvenance) -> str:
    """The sha256 of *record*'s canonical JSON, mirrored on the preserved event."""
    return hashlib.sha256(canonical_record(record).encode("utf-8")).hexdigest()


def fix_seed(
    worktree: Path,
    *,
    base_branch: str,
    plan_text: str | None,
    allowed_files: frozenset[str] | None,
    diagnostics: str,
    fallback_base: str,
) -> ProvenanceSeed:
    """The seed for a refused FIX cycle: stage ``fix``, kind ``other``, no repair.

    ``base`` is the merge-base of the loop's diff base and ``HEAD``; a failing
    merge-base falls back to *fallback_base* (the cycle's baseline head), so a
    record is still written.
    """
    try:
        base = git_output(
            ["merge-base", resolve_loop_diff_base(worktree, base_branch), "HEAD"],
            cwd=worktree,
        ).strip()
    except (subprocess.CalledProcessError, OSError, CwError):
        base = fallback_base
    return ProvenanceSeed(
        stage="fix",
        base=base,
        plan_digest=digest_plan_text(plan_text),
        fence=allowed_files,
        kind=RefusalKind.OTHER,
        diagnostics=diagnostics,
    )


def _parse_record(lines: list[str]) -> RefusedProvenance | MalformedProvenance:
    """The record on the message's second line; nothing may follow it."""
    if len(lines) < _MESSAGE_LINES or any(
        line.strip() for line in lines[_MESSAGE_LINES:]
    ):
        return MalformedProvenance("the message is not the sentinel and one record")
    try:
        return RefusedProvenance.model_validate_json(lines[1])
    except ValidationError as exc:
        return MalformedProvenance(f"invalid record: {exc.error_count()} errors")


def read_provenance(worktree: Path, ref: str) -> ProvenanceRead:
    """Read *ref*'s provenance. Never raises: a git failure is ``Malformed``."""
    try:
        raw = git_output(["cat-file", "commit", ref], cwd=worktree, errors="replace")
    except (subprocess.CalledProcessError, OSError) as exc:
        return MalformedProvenance(f"could not read {ref}: {type(exc).__name__}")
    lines = raw.partition("\n\n")[2].splitlines()
    if not lines or _SUBJECT.match(lines[0]) is None:
        return LegacyProvenance()
    record = _parse_record(lines)
    if isinstance(record, MalformedProvenance):
        return record
    try:
        actual = manifest_of(worktree, ref)
    except (subprocess.CalledProcessError, OSError) as exc:
        return MalformedProvenance(f"could not list the tree: {type(exc).__name__}")
    if actual != record.manifest:
        return MalformedProvenance("the manifest disagrees with the pinned tree")
    return ValidProvenance(record)
