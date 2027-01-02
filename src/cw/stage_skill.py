"""Load one portable stage skill as a stable snapshot for the whole round."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from cw import skills_bundle
from cw.exceptions import CwError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

_NAME = "cw-stage-review"
_ENTRY = "SKILL.md"
_POSTING = "references/posting.md"
_SLOT = re.compile(r"{{([^{}]*)}}")
_ENTRY_SLOTS = {
    "ticket_id",
    "client_name",
    "reviewed_sha",
    "source",
    "snapshot",
    "role_files",
    _POSTING,
    "bindings",
}
_POST_SLOTS = {"reviewer_label", "reviewed_sha", "shard", "posts_rule", "post_commands"}


class StageSkillError(CwError):
    """The selected REVIEW procedure could not be delivered."""


@dataclass(frozen=True)
class ReviewSkill:
    """The complete verified sources and the template derived from them."""

    entry_path: Path
    entry: str
    posting: str
    template: str

    def bind(self, **inputs: str) -> str:
        """Substitute only slots in the source. Values are literal data."""
        inputs["source"] = json.dumps(str(self.entry_path))
        return _SLOT.sub(lambda match: inputs[match[1]], self.template)


def _candidates(worktree: Path) -> Iterator[tuple[str, Path]]:
    relative = Path("skills") / _NAME
    yield "worktree", worktree / ".claude" / relative
    yield "installed", Path.home() / ".claude" / relative
    yield "packaged", skills_bundle.packaged_data_dir() / relative
    if root := skills_bundle.checkout_root():
        yield "editable", root / ".claude" / relative


class _Stamp(NamedTuple):
    device: int
    inode: int
    size: int
    modified: int
    changed: int


def _stamp(info: os.stat_result) -> _Stamp:
    return _Stamp(
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    )


@contextmanager
def _checking(path: Path) -> Iterator[None]:
    """Keep the selected path even when an OS error names only a link target."""
    try:
        yield
    except OSError as exc:
        msg = f"{path}: {exc}"
        raise ValueError(msg) from exc


def _record(path: Path) -> tuple[Path, _Stamp]:
    with _checking(path):
        target = path.resolve(strict=True)
        info = path.stat()
    expected = stat.S_ISDIR if path.name == _NAME else stat.S_ISREG
    if not expected(info.st_mode):
        msg = f"{path} has the wrong file type"
        raise ValueError(msg)
    return target, _stamp(info)


def _read(stream: BinaryIO) -> bytes:
    with _checking(Path(stream.name)):
        return stream.read()


def _verify_handle(path: Path, stream: BinaryIO, expected: _Stamp) -> None:
    with _checking(path):
        if _stamp(os.fstat(stream.fileno())) != expected:
            msg = f"{path} changed during loading"
            raise ValueError(msg)


def _snapshot(directory: Path) -> tuple[Path, bytes, bytes]:
    """Keep both handles open. A rename can leave an old handle readable."""
    paths = (directory / _ENTRY, directory / _POSTING)
    initial = {path: _record(path) for path in (directory, *paths)}
    with ExitStack() as stack:
        streams: dict[Path, BinaryIO] = {}
        for path in paths:
            with _checking(path):
                streams[path] = stack.enter_context(path.open("rb"))
        for path, stream in streams.items():
            _verify_handle(path, stream, initial[path][1])
        entry, posting = (_read(stream) for stream in streams.values())
        for path, stream in streams.items():
            _verify_handle(path, stream, initial[path][1])
        # A retargeted install changes both child paths. Report the link itself
        # first, while still naming a replaced file if its parent also changed.
        changed = [path for path, before in initial.items() if _record(path) != before]
        if changed:
            msg = "\n".join(f"{path} changed during loading" for path in changed)
            raise ValueError(msg)
    return initial[paths[0]][0], entry, posting


def _decode(asset: str, data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{asset}: {exc}"
        raise ValueError(msg) from exc
    if not text.strip():
        msg = f"{asset} is empty"
        raise ValueError(msg)
    return text


def _validate_slots(asset: str, text: str, required: set[str]) -> None:
    slots = set(_SLOT.findall(text))
    if slots != required:
        msg = (
            f"{asset} missing slots {sorted(required - slots)}, "
            f"unknown slots {sorted(slots - required)}"
        )
        raise ValueError(msg)


def _load(directory: Path) -> ReviewSkill:
    path, entry_bytes, posting_bytes = _snapshot(directory)
    entry = _decode(_ENTRY, entry_bytes)
    posting = _decode(_POSTING, posting_bytes)
    header, fence, body = entry.partition("\n---\n")
    if not header.startswith("---\n") or not fence:
        msg = f"{_ENTRY} requires frontmatter"
        raise ValueError(msg)
    for key, expected in (("name", _NAME), ("cw-stage-version", "1")):
        if re.findall(rf"^{key}:[ \t]*(.*)$", header, re.MULTILINE) != [expected]:
            msg = f"{_ENTRY} requires {key}: {expected}"
            raise ValueError(msg)
    _validate_slots(_ENTRY, body, _ENTRY_SLOTS)
    _validate_slots(_POSTING, posting, _POST_SLOTS)
    include = "{{" + _POSTING + "}}"
    if body.count(include) != 1:
        msg = f"{_ENTRY} requires exactly one {include}"
        raise ValueError(msg)
    if body.count("{{bindings}}") != 1 or not body.rstrip().endswith("{{bindings}}"):
        msg = f"{_ENTRY} must end with a single bindings slot"
        raise ValueError(msg)
    return ReviewSkill(path, entry, posting, body.rstrip().replace(include, posting))


def load_review_skill(worktree: Path) -> ReviewSkill:
    """Only an absent directory allows the next source, never a broken link."""
    prefix = "REVIEW session never started"
    for source, directory in _candidates(worktree):
        try:
            try:
                directory.lstat()
            except FileNotFoundError:
                continue
            return _load(directory)
        except (OSError, ValueError) as exc:
            msg = f"{prefix}: {source} {directory}: {exc}"
            raise StageSkillError(msg) from exc
    msg = f"{prefix}: no worktree, installed, packaged or editable {_NAME}/{_ENTRY}"
    raise StageSkillError(msg)
