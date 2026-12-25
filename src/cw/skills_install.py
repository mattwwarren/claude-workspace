"""Materialize cw's packaged skills bundle into ``~/.claude`` (#4111).

``cw skills install`` copies the files ``cw.skills_bundle.load_bundle`` lists.
It shares two state files with ``scripts/install-skills.sh``:

- ``.cw-skills-manifest`` is the ownership record, one entry per line at the
  bash installer's granularity (``skills/<name>``, a file's relpath elsewhere).
  Only an entry in the previous manifest is ever replaced as a link or pruned.
- ``.cw-agents-baseline/<name>`` holds the agent copy cw last wrote, so a later
  bash run sees no false conflict.

It adds ``.cw-skills-receipt.json``: the cw version and a sha256 per written
file, which tells an unmodified copy (safe to upgrade or prune) from an edited
one (refused unless ``--force``, which backs the current copy up first under
``.cw-skills-backups/<stamp>/``).

Nothing outside the manifest, the receipt and the bundle's own paths is ever
touched, and nothing is written or deleted through a symlinked directory below
a top-level root.

``preview_refusals`` reports, without writing anything, what an install without
``--force`` would refuse; ``cw doctor`` uses it to name the right remedy (#4564).
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from cw.atomic import atomic_write_bytes, atomic_write_text
from cw.exceptions import CwError
from cw.skills_bundle import ASSET_ROOTS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cw.skills_bundle import BundleAsset, SkillsBundle

logger = logging.getLogger(__name__)

MANIFEST_NAME = ".cw-skills-manifest"
RECEIPT_NAME = ".cw-skills-receipt.json"
BASELINE_DIR = ".cw-agents-baseline"
BACKUP_DIR = ".cw-skills-backups"

REASON_FOREIGN = "not installed by cw"
REASON_EDITED = "edited since cw wrote it"
REASON_FOREIGN_LINK = "symlink cw did not create"
REASON_DIR = "a directory is in the way"
REASON_ORPHAN_EDITED = "no longer shipped but edited since cw wrote it"
REASON_PARENT_LINK = "parent directory is a symlink; remove the link and re-run"

_SKILLS_PREFIX = "skills/"
_AGENTS_PREFIX = "agents/"
_SHEBANG = b"#!"
_EXEC_MODE = 0o755
_FILE_MODE = 0o644
_MODE_BITS = 0o777
_MIN_ENTRY_PARTS = 2
_BACKUP_STAMP = "%Y%m%dT%H%M%S%fZ"
_BYTECODE_DIR = "__pycache__"


class SkillsReceipt(BaseModel):
    """The version stamp and per-file hashes of the last ``cw skills install``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    cw_version: str
    files: dict[str, str]


class ActionKind(StrEnum):
    """What the installer did to one path; the value is the report verb."""

    REPLACED_LINK = "replaced link"
    BACKED_UP = "backed up"
    WROTE = "wrote"
    UNCHANGED = "unchanged"
    PRUNED = "pruned"
    REFUSED = "refused"


@dataclass(frozen=True)
class Action:
    """One step of an install, relative to the destination ``~/.claude``."""

    kind: ActionKind
    path: str
    link_target: str | None = None
    backup: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class InstallReport:
    """Every action of one install, in execution order."""

    actions: tuple[Action, ...]

    def count(self, kind: ActionKind) -> int:
        """Number of actions of *kind*."""
        return sum(1 for action in self.actions if action.kind is kind)


@dataclass
class _Run:
    """Mutable state shared by the install and prune helpers."""

    home: Path
    force: bool
    owned_order: tuple[str, ...]
    old_files: dict[str, str]
    actions: list[Action] = field(default_factory=list)
    entries: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    stamp: str | None = None

    @property
    def owned(self) -> frozenset[str]:
        return frozenset(self.owned_order)

    def record(self, action: Action) -> None:
        self.actions.append(action)
        logger.debug("skills install: %s %s", action.kind, action.path)

    def refuse(self, path: str, reason: str) -> None:
        self.record(Action(ActionKind.REFUSED, path, reason=reason))

    def keep_entry(self, entry: str) -> None:
        if entry not in self.entries:
            self.entries.append(entry)

    def keep_old_file(self, relpath: str) -> None:
        if relpath in self.old_files:
            self.files[relpath] = self.old_files[relpath]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mode_for(data: bytes) -> int:
    return _EXEC_MODE if data.startswith(_SHEBANG) else _FILE_MODE


def _valid_entry(line: str) -> bool:
    """Relative, no ``..``, under a known root, at least two parts."""
    path = PurePosixPath(line)
    parts = path.parts
    return (
        not path.is_absolute()
        and len(parts) >= _MIN_ENTRY_PARTS
        and parts[0] in ASSET_ROOTS
        and ".." not in parts
        and str(path) == line
    )


def _read_manifest(home: Path) -> tuple[str, ...]:
    path = home / MANIFEST_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read {path}: {exc}"
        raise CwError(msg) from exc
    entries: list[str] = []
    for line in text.splitlines():
        if not line:
            continue
        if _valid_entry(line):
            entries.append(line)
        else:
            logger.warning("skills install: ignoring invalid manifest entry: %s", line)
    return tuple(entries)


def read_receipt(claude_home: Path) -> SkillsReceipt | None:
    """Return the install receipt; None when it is absent, unreadable or invalid."""
    path = claude_home / RECEIPT_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        logger.warning("skills install: ignoring unreadable receipt %s", path)
        return None
    try:
        return SkillsReceipt.model_validate_json(raw)
    except ValidationError:
        logger.warning("skills install: ignoring corrupt receipt %s", path)
        return None


def _receipt_files(home: Path) -> dict[str, str]:
    receipt = read_receipt(home)
    if receipt is None:
        return {}
    files: dict[str, str] = {}
    for relpath, digest in receipt.files.items():
        if _valid_entry(relpath):
            files[relpath] = digest
        else:
            logger.warning(
                "skills install: ignoring invalid receipt entry: %s", relpath
            )
    return files


def _linked_parent(home: Path, relpath: str) -> bool:
    """True when a directory between the top-level root and *relpath* is a link."""
    parts = PurePosixPath(relpath).parts
    current = home / parts[0]
    for part in parts[1:-1]:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _backup(run: _Run, relpath: str, *, move: bool) -> None:
    """Save the current *relpath* under the run's backup directory.

    ``move`` takes it out of the way; otherwise it is copied (a symlink as a
    symlink) and the caller renames the new content over it.
    """
    if run.stamp is None:
        run.stamp = datetime.now(UTC).strftime(_BACKUP_STAMP)
    rel_backup = f"{BACKUP_DIR}/{run.stamp}/{relpath}"
    saved = run.home / rel_backup
    saved.parent.mkdir(parents=True, exist_ok=True)
    source = run.home / relpath
    if move:
        shutil.move(source, saved)
    else:
        shutil.copy2(source, saved, follow_symlinks=False)
    run.record(Action(ActionKind.BACKED_UP, relpath, backup=rel_backup))


def _baseline_path(run: _Run, relpath: str) -> Path:
    return run.home / BASELINE_DIR / relpath.removeprefix(_AGENTS_PREFIX)


def _record_baseline(run: _Run, relpath: str, data: bytes) -> None:
    if not relpath.startswith(_AGENTS_PREFIX):
        return
    baseline = _baseline_path(run, relpath)
    if baseline.is_file() and baseline.read_bytes() == data:
        return
    baseline.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(baseline, data, mode=_FILE_MODE)


def _cw_wrote(run: _Run, relpath: str, current: bytes) -> bool:
    """True when *current* is the copy cw last wrote at *relpath*."""
    if run.old_files.get(relpath) == _sha(current):
        return True
    if not relpath.startswith(_AGENTS_PREFIX):
        return False
    baseline = _baseline_path(run, relpath)
    return baseline.is_file() and baseline.read_bytes() == current


def _write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(dest, data, mode=_mode_for(data))


def _wrote(run: _Run, asset: BundleAsset, data: bytes) -> None:
    run.record(Action(ActionKind.WROTE, asset.relpath))
    run.files[asset.relpath] = _sha(data)
    _record_baseline(run, asset.relpath, data)


def _unchanged(run: _Run, asset: BundleAsset, dest: Path, data: bytes) -> None:
    mode = _mode_for(data)
    if dest.stat().st_mode & _MODE_BITS != mode:
        dest.chmod(mode)
    run.record(Action(ActionKind.UNCHANGED, asset.relpath))
    run.files[asset.relpath] = _sha(data)
    _record_baseline(run, asset.relpath, data)


def _clear_link(run: _Run, asset: BundleAsset, dest: Path) -> bool:
    """Make way for a copy over the link at *dest*; False when refused."""
    if asset.entry in run.owned:
        target = str(dest.readlink())
        run.record(Action(ActionKind.REPLACED_LINK, asset.relpath, link_target=target))
        return True
    if not run.force:
        run.refuse(asset.relpath, REASON_FOREIGN_LINK)
        return False
    _backup(run, asset.relpath, move=False)
    return True


def _edit_reason(run: _Run, asset: BundleAsset) -> str:
    """Why a differing file cw did not write is refused: edited, or never cw's."""
    owned = asset.entry in run.owned or asset.relpath in run.old_files
    return REASON_EDITED if owned else REASON_FOREIGN


def _clear_file(run: _Run, asset: BundleAsset, current: bytes) -> bool:
    """Make way for a write over a differing regular file; False when refused."""
    if _cw_wrote(run, asset.relpath, current):
        return True
    if not run.force:
        run.refuse(asset.relpath, _edit_reason(run, asset))
        run.keep_old_file(asset.relpath)
        return False
    _backup(run, asset.relpath, move=False)
    return True


def _install_file(run: _Run, asset: BundleAsset) -> None:
    dest = run.home / asset.relpath
    if _linked_parent(run.home, asset.relpath):
        run.refuse(asset.relpath, REASON_PARENT_LINK)
        return
    data = asset.source.read_bytes()
    if dest.is_symlink():
        clear = _clear_link(run, asset, dest)
    elif dest.is_dir():
        clear = run.force
        if clear:
            _backup(run, asset.relpath, move=True)
        else:
            run.refuse(asset.relpath, REASON_DIR)
    elif dest.is_file():
        current = dest.read_bytes()
        if current == data:
            _unchanged(run, asset, dest, data)
            return
        clear = _clear_file(run, asset, current)
    else:
        clear = True
    if clear:
        _write_bytes(dest, data)
        _wrote(run, asset, data)


def _write_skill(run: _Run, assets: list[BundleAsset]) -> None:
    for asset in assets:
        data = asset.source.read_bytes()
        _write_bytes(run.home / asset.relpath, data)
        _wrote(run, asset, data)


def _install_skill_over_link(run: _Run, entry: str, assets: list[BundleAsset]) -> None:
    """Build the skill beside the link, then swap it in; never open the target."""
    dest = run.home / entry
    owned = entry in run.owned
    if not owned and not run.force:
        run.refuse(entry, REASON_FOREIGN_LINK)
        return
    payloads = [(asset, asset.source.read_bytes()) for asset in assets]
    with TemporaryDirectory(prefix=f".{dest.name}.cw-tmp.", dir=dest.parent) as root:
        tmp = Path(root) / dest.name
        for asset, data in payloads:
            _write_bytes(tmp / asset.relpath[len(entry) + 1 :], data)
        if owned:
            target = str(dest.readlink())
            run.record(Action(ActionKind.REPLACED_LINK, entry, link_target=target))
            dest.unlink()
        else:
            _backup(run, entry, move=True)
        tmp.rename(dest)
    for asset, data in payloads:
        _wrote(run, asset, data)


def _identical_dir(run: _Run, assets: list[BundleAsset]) -> bool:
    for asset in assets:
        path = run.home / asset.relpath
        if path.is_symlink() or not path.is_file():
            return False
        if path.read_bytes() != asset.source.read_bytes():
            return False
    return True


def _install_skill(run: _Run, entry: str, assets: list[BundleAsset]) -> None:
    dest = run.home / entry
    if dest.is_symlink():
        _install_skill_over_link(run, entry, assets)
        return
    if not dest.exists():
        _write_skill(run, assets)
        return
    if dest.is_dir() and (entry in run.owned or _identical_dir(run, assets)):
        for asset in assets:
            _install_file(run, asset)
        return
    if not run.force:
        run.refuse(entry, REASON_FOREIGN)
        return
    _backup(run, entry, move=True)
    _write_skill(run, assets)


def _group_by_entry(assets: Iterable[BundleAsset]) -> dict[str, list[BundleAsset]]:
    groups: dict[str, list[BundleAsset]] = {}
    for asset in assets:
        groups.setdefault(asset.entry, []).append(asset)
    return groups


def _install_entry(run: _Run, entry: str, assets: list[BundleAsset]) -> None:
    if entry.startswith(_SKILLS_PREFIX):
        _install_skill(run, entry, assets)
    else:
        _install_file(run, assets[0])
    installed = any(asset.relpath in run.files for asset in assets)
    if installed or (entry in run.owned and os.path.lexists(run.home / entry)):
        run.keep_entry(entry)


def _remove_empty_dirs(top: Path, *, include_top: bool) -> None:
    for current, _dirs, _files in os.walk(top, topdown=False):
        path = Path(current)
        if path == top and not include_top:
            continue
        if not any(path.iterdir()):
            path.rmdir()


def _orphan_modified(run: _Run, relpath: str, target: Path) -> bool:
    """True when the orphan at *target* is not the plain file cw last wrote."""
    return not (target.is_file() and _cw_wrote(run, relpath, target.read_bytes()))


def _prune_file(run: _Run, relpath: str, *, entry: bool) -> None:
    """Prune one orphan file; *entry* marks a manifest entry (else a receipt file)."""
    target = run.home / relpath
    if _linked_parent(run.home, relpath) or not os.path.lexists(target):
        return
    if target.is_symlink():
        if entry:
            target.unlink()
            run.record(Action(ActionKind.PRUNED, relpath))
        return
    if _orphan_modified(run, relpath, target):
        if not run.force:
            run.refuse(relpath, REASON_ORPHAN_EDITED)
            run.keep_old_file(relpath)
            if entry:
                run.keep_entry(relpath)
            return
        _backup(run, relpath, move=True)
    else:
        target.unlink()
    run.record(Action(ActionKind.PRUNED, relpath))
    if relpath.startswith(_AGENTS_PREFIX):
        _baseline_path(run, relpath).unlink(missing_ok=True)
    if not entry and len(PurePosixPath(relpath).parts) > _MIN_ENTRY_PARTS + 1:
        # A file below a still-shipped skill's subdirectory: drop the
        # subdirectory once empty, never the skill or the root itself.
        _remove_empty_dirs(target.parent, include_top=True)


def _prune_skill_dir(run: _Run, entry: str) -> None:
    """Delete the unmodified recorded files of a no-longer-shipped skill."""
    target = run.home / entry
    recorded = {k: v for k, v in run.old_files.items() if k.startswith(f"{entry}/")}
    for relpath, digest in recorded.items():
        path = run.home / relpath
        if _linked_parent(run.home, relpath) or path.is_symlink():
            continue
        if path.is_file() and _sha(path.read_bytes()) == digest:
            path.unlink()
    for cache in sorted(target.rglob(_BYTECODE_DIR)):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
    _remove_empty_dirs(target, include_top=True)
    if os.path.lexists(target):
        if not run.force:
            run.refuse(entry, REASON_ORPHAN_EDITED)
            run.keep_entry(entry)
            for relpath in recorded:
                if (run.home / relpath).is_file():
                    run.keep_old_file(relpath)
            return
        _backup(run, entry, move=True)
    run.record(Action(ActionKind.PRUNED, entry))


def _prune_entry(run: _Run, entry: str) -> None:
    if _linked_parent(run.home, entry):
        return
    target = run.home / entry
    if not target.is_symlink() and target.is_dir() and entry.startswith(_SKILLS_PREFIX):
        _prune_skill_dir(run, entry)
        return
    _prune_file(run, entry, entry=True)


def _under(relpath: str, entries: Iterable[str]) -> bool:
    return any(relpath == e or relpath.startswith(f"{e}/") for e in entries)


def _orphans(run: _Run, bundle: SkillsBundle) -> tuple[list[str], list[str]]:
    """Manifest entries, then receipt-only files, that *bundle* no longer ships."""
    shipped_entries = {asset.entry for asset in bundle.assets}
    shipped_files = {asset.relpath for asset in bundle.assets}
    entries = [e for e in run.owned_order if e not in shipped_entries]
    files = [
        relpath
        for relpath in sorted(run.old_files)
        if relpath not in shipped_files and not _under(relpath, entries)
    ]
    return entries, files


def _prune(run: _Run, bundle: SkillsBundle) -> None:
    entries, files = _orphans(run, bundle)
    for entry in entries:
        _prune_entry(run, entry)
    for relpath in files:
        _prune_file(run, relpath, entry=False)


def _write_state(run: _Run, cw_version: str) -> None:
    manifest = "".join(f"{entry}\n" for entry in run.entries)
    atomic_write_text(run.home / MANIFEST_NAME, manifest)
    receipt = SkillsReceipt(
        cw_version=cw_version, files=dict(sorted(run.files.items()))
    )
    atomic_write_text(run.home / RECEIPT_NAME, receipt.model_dump_json(indent=2) + "\n")


def _run_install(run: _Run, bundle: SkillsBundle, cw_version: str) -> None:
    run.home.mkdir(parents=True, exist_ok=True)
    for entry, assets in _group_by_entry(bundle.assets).items():
        _install_entry(run, entry, assets)
    _prune(run, bundle)
    _write_state(run, cw_version)


def install_skills(
    claude_home: Path, bundle: SkillsBundle, *, cw_version: str, force: bool
) -> InstallReport:
    """Copy *bundle* into *claude_home* and prune what cw no longer ships.

    Raises ``CwError`` for an unreadable manifest (before anything is written)
    and for any ``OSError`` met on the way.
    """
    run = _Run(
        home=claude_home,
        force=force,
        owned_order=_read_manifest(claude_home),
        old_files=_receipt_files(claude_home),
    )
    try:
        _run_install(run, bundle, cw_version)
    except OSError as exc:
        msg = f"skills install failed: {exc}"
        raise CwError(msg) from exc
    report = InstallReport(actions=tuple(run.actions))
    logger.info(
        "skills install: version=%s dest=%s written=%d unchanged=%d pruned=%d "
        "refused=%d",
        cw_version,
        claude_home,
        report.count(ActionKind.WROTE),
        report.count(ActionKind.UNCHANGED),
        report.count(ActionKind.PRUNED),
        report.count(ActionKind.REFUSED),
    )
    return report


def _file_refusal(run: _Run, asset: BundleAsset) -> str | None:
    """Why ``_install_file`` would refuse *asset* without ``--force``, or None."""
    dest = run.home / asset.relpath
    if _linked_parent(run.home, asset.relpath):
        return REASON_PARENT_LINK
    if dest.is_symlink():
        return None if asset.entry in run.owned else REASON_FOREIGN_LINK
    if dest.is_dir():
        return REASON_DIR
    if dest.is_file():
        current = dest.read_bytes()
        same = current == asset.source.read_bytes()
        if not same and not _cw_wrote(run, asset.relpath, current):
            return _edit_reason(run, asset)
    return None


def _preview_files(run: _Run, assets: list[BundleAsset]) -> None:
    for asset in assets:
        reason = _file_refusal(run, asset)
        if reason is not None:
            run.refuse(asset.relpath, reason)


def _preview_skill(run: _Run, entry: str, assets: list[BundleAsset]) -> None:
    """Record what ``_install_skill`` would refuse."""
    dest = run.home / entry
    owned = entry in run.owned
    if dest.is_symlink():
        if not owned:
            run.refuse(entry, REASON_FOREIGN_LINK)
    elif not dest.exists():
        return
    elif dest.is_dir() and (owned or _identical_dir(run, assets)):
        _preview_files(run, assets)
    else:
        run.refuse(entry, REASON_FOREIGN)


def _skill_dir_modified(run: _Run, target: Path) -> bool:
    """True when pruning would leave anything in the orphan skill at *target*.

    ``rglob`` does not descend into links, so a link is itself a leftover.
    """
    for path in target.rglob("*"):
        if _BYTECODE_DIR in path.relative_to(target).parts[:-1]:
            continue
        if path.is_symlink():
            return True
        relpath = path.relative_to(run.home).as_posix()
        if not path.is_dir() and _orphan_modified(run, relpath, path):
            return True
    return False


def _preview_orphan(run: _Run, relpath: str, *, entry: bool) -> None:
    """Record whether pruning would refuse *relpath*; *entry* as in ``_prune_file``."""
    target = run.home / relpath
    if _linked_parent(run.home, relpath) or target.is_symlink() or not target.exists():
        return
    if entry and target.is_dir() and relpath.startswith(_SKILLS_PREFIX):
        modified = _skill_dir_modified(run, target)
    else:
        modified = _orphan_modified(run, relpath, target)
    if modified:
        run.refuse(relpath, REASON_ORPHAN_EDITED)


def preview_refusals(claude_home: Path, bundle: SkillsBundle) -> tuple[Action, ...]:
    """Return what ``install_skills(..., force=False)`` would refuse; write nothing.

    Raises ``CwError`` for an unreadable manifest and ``OSError`` for a file that
    cannot be read.
    """
    run = _Run(
        home=claude_home,
        force=False,
        owned_order=_read_manifest(claude_home),
        old_files=_receipt_files(claude_home),
    )
    for entry, assets in _group_by_entry(bundle.assets).items():
        if entry.startswith(_SKILLS_PREFIX):
            _preview_skill(run, entry, assets)
        else:
            _preview_files(run, assets)
    entries, files = _orphans(run, bundle)
    for entry in entries:
        _preview_orphan(run, entry, entry=True)
    for relpath in files:
        _preview_orphan(run, relpath, entry=False)
    return tuple(run.actions)
