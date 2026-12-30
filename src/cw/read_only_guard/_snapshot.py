"""The before/after state of a read-only turn (#4249, RFC 0024 S1, R2 and R5).

:func:`take_snapshot` generalizes the retired ``worktree_state`` (which read
only ``HEAD`` and ``git status --porcelain``). A :class:`TurnSnapshot` adds the
branch, an index digest, unfinished-operation markers and unmerged paths, a
content digest of every status path (so an edit to an already-dirty file is
seen), digests of the authoritative ``.cw/`` artifacts (which
``.git/info/exclude`` hides from status), and digests of every ignore source
(so a turn cannot hide a write by ignoring it).

Gitignored caches are not a change: the ignored listing is recorded by name
only (a wholly ignored directory is one ``dir/`` entry, nothing inside it is
read), and it never takes part in equality. It is the evidence the restore uses
to never delete a file that existed before the turn.

:func:`scratch_snapshot` is the git-free variant for turns that run in a
scratch directory (courier; R9).

Imports of :mod:`cw.stage_verification.baseline` and
:mod:`cw.codex_fix_loop.gate_autofix` are function-local: both reach
:mod:`cw.codex_review`, which imports this package (see ``pyproject.toml``).
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from cw._git import git_output, run_git
from cw.exceptions import CwError
from cw.tolerated_paths import CHECK_POST_REVIEW_MUTATION, split_tolerated

#: The ``git ls-files -v`` tag of a skip-worktree entry.
_SKIP_WORKTREE_TAG = "S"

#: Authoritative cw artifacts inside the worktree. ``.cw/`` is excluded from
#: status, so each is hashed directly; absent is a value (R5). A plan or ledger
#: path constant under ``.cw/`` must be listed here
#: (``tests/test_read_only_guard_snapshot.py`` scans for them).
AUTHORITATIVE_CW_ARTIFACTS: tuple[str, ...] = (
    ".cw/plan.md",
    ".cw/plan-draft.md",
    ".cw/review-convergence.json",
    ".cw/prep-pr-convergence.json",
    ".claude/review-verdict.json",
)
#: Ledger directories whose ``round-N-verdict.json`` files are also hashed (A3).
ROUND_VERDICT_DIRS: tuple[str, ...] = (
    ".cw/review-convergence",
    ".cw/prep-pr-convergence",
)
_ROUND_VERDICT_GLOB = "round-*-verdict.json"

ABSENT = "absent"
_SURROGATE = "surrogateescape"
_SURROGATE_ENC = "utf-8"
_STATUS_ARGV = ("status", "--porcelain=v1", "-z", "--untracked-files=all")
_GITIGNORE = ".gitignore"
_SKIP_DIR = ".git"
# `git symbolic-ref -q` / `git config --get`: exit 1 means "unset", not an error.
_UNSET_EXIT = 1
_RENAME_CODES = "RC"
_LABEL_INFO_EXCLUDE = "info/exclude"
_LABEL_EXCLUDES_FILE = "core.excludesFile"
_CHUNK_BYTES = 1 << 16
#: How many changed status lines :meth:`SnapshotDiff.describe` quotes.
_DESCRIBE_LINES = 5

type StatusEntry = tuple[str, tuple[str, ...]]


@dataclass(frozen=True)
class TurnSnapshot:
    """One read of a worktree's git state plus content digests.

    Equality compares every field except ``ignored_entries`` (names only, so
    cache churn is not a change).
    """

    head: str
    branch: str | None
    status: tuple[StatusEntry, ...]
    index_digest: str
    operations: tuple[str, ...]
    unmerged: tuple[str, ...]
    digests: tuple[tuple[str, str], ...]
    artifacts: tuple[tuple[str, str], ...]
    ignore_sources: tuple[tuple[str, str], ...]
    ignored_entries: frozenset[str] = field(default=frozenset(), compare=False)
    tolerated_status: tuple[StatusEntry, ...] = field(default=(), compare=False)
    tolerated_hidden: tuple[tuple[str, str], ...] = field(default=(), compare=False)
    hidden: tuple[str, ...] = field(default=(), compare=False)

    @property
    def clean(self) -> bool:
        """No status entries, unfinished-operation markers or unmerged paths."""
        return not (self.status or self.operations or self.unmerged)

    def git_state(self) -> tuple[object, ...]:
        """The git fields a completed restore must return to (artifacts aside)."""
        return (
            self.head,
            self.branch,
            self.status,
            self.index_digest,
            self.operations,
            self.unmerged,
            self.digests,
        )

    def status_paths(self) -> tuple[str, ...]:
        """Every path the status names (both sides of a rename), sorted."""
        return tuple(sorted({path for _, paths in self.status for path in paths}))


@dataclass(frozen=True)
class SnapshotDiff:
    """What changed between two snapshots: HEAD, status lines, and paths."""

    head_before: str
    head_after: str
    status_lines: tuple[str, ...]
    paths: tuple[str, ...]

    def describe(self) -> str:
        """``HEAD a -> b``, else changed status lines, else changed content."""
        from cw.stage_verification.baseline import c_quote

        if self.head_before != self.head_after:
            return f"HEAD {self.head_before} -> {self.head_after}"
        if self.status_lines:
            return "git status changed: " + " | ".join(
                self.status_lines[:_DESCRIBE_LINES]
            )
        return "content changed: " + ", ".join(c_quote(path) for path in self.paths)


def _snapshot_error(worktree: Path, exc: Exception) -> CwError:
    msg = f"Cannot read the git state of worktree '{worktree}': {exc}"
    return CwError(msg)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _walk_files(root: Path, *, skip: str | None = None) -> list[Path]:
    """Every file and symlink under *root*, sorted; symlinked dirs not followed."""
    found: list[Path] = []

    def _raise_walk_error(error: OSError) -> None:
        raise error

    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_walk_error):
        base = Path(dirpath)
        links = [name for name in dirnames if (base / name).is_symlink()]
        dirnames[:] = sorted(
            name for name in dirnames if name != skip and name not in links
        )
        found.extend(base / name for name in sorted([*filenames, *links]))
    return found


def _tree_digest(root: Path) -> str:
    """Digest a directory entry (nested repo or submodule), skipping ``.git``."""
    digest = hashlib.sha256()
    for child in _walk_files(root, skip=_SKIP_DIR):
        relative = os.fsencode(child.relative_to(root).as_posix())
        digest.update(
            relative
            + b"\0"
            + path_digest(child).encode(_SURROGATE_ENC, _SURROGATE)
            + b"\0"
        )
    return "dir:" + digest.hexdigest()


def path_digest(path: Path) -> str:
    """``mode:sha256``, ``link:<target>``, a directory digest, or ``absent``."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ABSENT
    if stat.S_ISLNK(info.st_mode):
        return "link:" + str(path.readlink())
    if stat.S_ISDIR(info.st_mode):
        return _tree_digest(path)
    return f"{stat.S_IMODE(info.st_mode):o}:{_sha256_file(path)}"


def _filter_status(
    entries: list[StatusEntry], tolerated: frozenset[str], *, log_tolerated: bool
) -> tuple[StatusEntry, ...]:
    """Drop entries whose single path is tolerated; a rename never matches."""
    if not tolerated:
        return tuple(entries)
    rendered = "".join(
        f"{code} {paths[0]}\n"
        for code, paths in entries
        if len(paths) == 1 and "\n" not in paths[0]
    )
    split = split_tolerated(
        rendered,
        tolerated,
        check=CHECK_POST_REVIEW_MUTATION if log_tolerated else None,
    )
    removed = frozenset(split.paths)
    return tuple(
        (code, paths)
        for code, paths in entries
        if not (len(paths) == 1 and paths[0] in removed)
    )


def _index_digest(worktree: Path, tolerated: frozenset[str]) -> str:
    out = git_output(["ls-files", "-s", "-z"], cwd=worktree, errors=_SURROGATE)
    digest = hashlib.sha256()
    for record in out.split("\0"):
        if not record or record.split("\t", 1)[-1] in tolerated:
            continue
        digest.update(os.fsencode(record) + b"\0")
    # ``ls-files -s`` omits the flags that hide a path from ``git status``.
    for tag, path in _hidden_entries(worktree):
        if path not in tolerated:
            digest.update(os.fsencode(f"{tag} {path}") + b"\0")
    return digest.hexdigest()


def _hidden_entries(worktree: Path) -> list[tuple[str, str]]:
    """``(tag, path)`` for tracked paths ``git status`` will not report.

    ``ls-files -v`` tags an assume-unchanged entry in lower case and a
    skip-worktree entry ``S``.
    """
    out = git_output(["ls-files", "-v", "-z"], cwd=worktree, errors=_SURROGATE)
    entries = (record.split(" ", 1) for record in out.split("\0") if record)
    return [
        (tag, path)
        for tag, path in entries
        if tag.islower() or tag == _SKIP_WORKTREE_TAG
    ]


def _hidden_paths(worktree: Path, tolerated: frozenset[str]) -> set[str]:
    """Hidden tracked paths; only these need hashing outside the status list."""
    return {path for _, path in _hidden_entries(worktree) if path not in tolerated}


def _git_or_unset(worktree: Path, argv: list[str]) -> str | None:
    """Stdout of ``git *argv`` on exit 0, ``None`` on exit 1; raise otherwise."""
    result = run_git(argv, cwd=worktree, capture_output=True)
    if result.returncode == 0:
        return result.stdout
    if result.returncode == _UNSET_EXIT:
        return None
    raise subprocess.CalledProcessError(
        result.returncode, ["git", *argv], output=result.stdout, stderr=result.stderr
    )


def _branch(worktree: Path) -> str | None:
    out = _git_or_unset(worktree, ["symbolic-ref", "-q", "HEAD"])
    return None if out is None else out.strip()


def _absolute(worktree: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else worktree / path


def _excludes_file(worktree: Path) -> Path:
    """The global excludes file: ``core.excludesFile``, else the XDG default."""
    argv = ["config", "--type=path", "--get", "core.excludesFile"]
    out = _git_or_unset(worktree, argv)
    if out is not None:
        return _absolute(worktree, out.strip())
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "git" / "ignore"


def _self_ignoring(worktree: Path, paths: list[str]) -> set[str]:
    """The ``.gitignore`` files among *paths* that their own rules ignore (A12).

    A cache directory that drops a ``*`` ``.gitignore`` into itself ignores
    that file too; it is not a source. ``git check-ignore -v`` names the rule's
    source file before the tab and the (C-quoted) path after it.
    """
    from cw.stage_verification.baseline import c_quote

    if not paths:
        return set()
    out = _git_or_unset(worktree, ["check-ignore", "-v", "--", *paths]) or ""
    by_quoted = {c_quote(path): path for path in paths}
    found: set[str] = set()
    for line in out.splitlines():
        source_and_rule, _, quoted = line.partition("\t")
        source = source_and_rule.rsplit(":", 2)[0]
        if quoted in by_quoted and source == quoted:
            found.add(by_quoted[quoted])
    return found


def _gitignore_paths(
    worktree: Path, status: tuple[StatusEntry, ...], ignored: frozenset[str]
) -> set[str]:
    """Tracked, status-listed, or visibly ignored ``.gitignore`` files (A12)."""
    tracked = git_output(
        ["ls-files", "-z", "--cached", "--", ":(glob)**/.gitignore"],
        cwd=worktree,
        errors=_SURROGATE,
    )
    paths = {path for path in tracked.split("\0") if path}
    paths.update(
        path for _, entry in status for path in entry if Path(path).name == _GITIGNORE
    )
    hidden = sorted(path for path in ignored if Path(path).name == _GITIGNORE)
    self_ignoring = _self_ignoring(worktree, hidden)
    ignored_directories = tuple(entry for entry in ignored if entry.endswith("/"))
    paths.update(
        path
        for path in hidden
        if path not in self_ignoring
        or not any(path.startswith(directory) for directory in ignored_directories)
    )
    return paths


def _ignore_sources(
    worktree: Path,
    status: tuple[StatusEntry, ...],
    ignored: frozenset[str],
    tolerated: frozenset[str],
) -> tuple[tuple[str, str], ...]:
    exclude = _absolute(
        worktree,
        git_output(["rev-parse", "--git-path", "info/exclude"], cwd=worktree).strip(),
    )
    excludes_file = _excludes_file(worktree)
    sources = [
        (_LABEL_INFO_EXCLUDE, path_digest(exclude)),
        (
            _LABEL_EXCLUDES_FILE,
            f"{os.fsencode(excludes_file).hex()}:{path_digest(excludes_file)}",
        ),
    ]
    sources.extend(
        (path, path_digest(worktree / path))
        for path in sorted(_gitignore_paths(worktree, status, ignored))
        if path not in tolerated
    )
    return tuple(sources)


def _artifact_paths(worktree: Path) -> list[str]:
    paths = list(AUTHORITATIVE_CW_ARTIFACTS)
    for directory in ROUND_VERDICT_DIRS:
        paths.extend(
            sorted(
                path.relative_to(worktree).as_posix()
                for path in (worktree / directory).glob(_ROUND_VERDICT_GLOB)
            )
        )
    return paths


def _read(
    worktree: Path,
    tolerated: frozenset[str],
    *,
    log_tolerated: bool,
    authored: frozenset[str],
) -> TurnSnapshot:
    from cw.codex_fix_loop.gate_autofix import ignored_on_disk
    from cw.stage_verification.baseline import (
        OPERATION_MARKERS,
        marker_is_set,
        status_z_entries,
        unmerged_paths,
    )

    head = git_output(["rev-parse", "HEAD"], cwd=worktree).strip()
    branch = _branch(worktree)
    raw = git_output(list(_STATUS_ARGV), cwd=worktree, errors=_SURROGATE)
    status = _filter_status(
        status_z_entries(raw), tolerated, log_tolerated=log_tolerated
    )
    raw_status = status_z_entries(raw)
    tolerated_status = tuple(entry for entry in raw_status if entry not in status)
    ignored = ignored_on_disk(worktree)
    hidden = _hidden_paths(worktree, tolerated)
    tolerated_hidden = tuple(
        sorted(
            (path, path_digest(worktree / path))
            for _, path in _hidden_entries(worktree)
            if path in tolerated
        )
    )
    paths = sorted({path for _, entry in status for path in entry} | hidden)
    return TurnSnapshot(
        head=head,
        branch=branch,
        status=status,
        index_digest=_index_digest(worktree, tolerated),
        operations=tuple(m for m in OPERATION_MARKERS if marker_is_set(worktree, m)),
        unmerged=unmerged_paths(worktree),
        digests=tuple((path, path_digest(worktree / path)) for path in paths),
        artifacts=tuple(
            (path, path_digest(worktree / path))
            for path in _artifact_paths(worktree)
            if path not in authored
        ),
        ignore_sources=_ignore_sources(worktree, status, ignored, tolerated),
        ignored_entries=ignored,
        tolerated_status=tolerated_status,
        tolerated_hidden=tolerated_hidden,
        hidden=tuple(sorted(hidden)),
    )


def take_snapshot(
    worktree: Path,
    *,
    tolerated: frozenset[str] = frozenset(),
    log_tolerated: bool = False,
    authored: frozenset[str] = frozenset(),
) -> TurnSnapshot:
    """Read *worktree*'s :class:`TurnSnapshot`, or raise ``CwError``.

    *tolerated* (#3693) paths are filtered from status, digests, the index
    digest and the ignore sources; HEAD is never filtered. *log_tolerated*
    logs one WARNING per tolerated dirty path. *authored* (#4601) names the
    ``.cw/`` artifacts this role itself writes; they are left out of
    ``artifacts`` only, so staging one still changes the status and the index.
    """
    try:
        return _read(
            worktree, tolerated, log_tolerated=log_tolerated, authored=authored
        )
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        raise _snapshot_error(worktree, exc) from exc


def _render_entry(code: str, paths: tuple[str, ...]) -> str:
    from cw.stage_verification.baseline import c_quote

    if code[0] in _RENAME_CODES or code[1] in _RENAME_CODES:
        quoted = [c_quote(path) for path in reversed(paths)]
        return f"{code} {' -> '.join(quoted)}"
    return f"{code} {' '.join(c_quote(path) for path in paths)}"


def _changed_keys(
    before: tuple[tuple[str, str], ...], after: tuple[tuple[str, str], ...]
) -> set[str]:
    old, new = dict(before), dict(after)
    return {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}


def diff_snapshots(before: TurnSnapshot, after: TurnSnapshot) -> SnapshotDiff:
    """Name what differs between *before* and *after* (no file content)."""
    old_lines = {_render_entry(code, paths) for code, paths in before.status}
    new_lines = {_render_entry(code, paths) for code, paths in after.status}
    paths = _changed_keys(before.digests, after.digests)
    paths |= _changed_keys(before.artifacts, after.artifacts)
    paths |= _changed_keys(before.ignore_sources, after.ignore_sources)
    paths |= set(before.status_paths()) ^ set(after.status_paths())
    return SnapshotDiff(
        head_before=before.head,
        head_after=after.head,
        status_lines=tuple(sorted(old_lines ^ new_lines)),
        paths=tuple(sorted(paths)),
    )


def scratch_snapshot(
    root: Path, exclude: frozenset[str]
) -> tuple[tuple[str, str], ...]:
    """Digest every file under *root* except the *exclude* names; no git (R9).

    Raises ``CwError`` when *root* cannot be read.
    """
    if not root.is_dir():
        msg = f"Cannot read the scratch directory '{root}'"
        raise CwError(msg)
    entries: list[tuple[str, str]] = []
    try:
        for child in _walk_files(root):
            relative = child.relative_to(root).as_posix()
            if relative not in exclude:
                entries.append((relative, path_digest(child)))
    except OSError as exc:
        msg = f"Cannot read the scratch directory '{root}': {exc}"
        raise CwError(msg) from exc
    return tuple(entries)


def scratch_diff(
    before: tuple[tuple[str, str], ...], after: tuple[tuple[str, str], ...]
) -> tuple[str, ...]:
    """The sorted scratch-relative names whose digest changed."""
    return tuple(sorted(_changed_keys(before, after)))
