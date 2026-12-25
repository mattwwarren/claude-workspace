"""Repo-tracked ``.claude/{skills,commands,scripts}`` drift check for cw doctor.

Split out as a leaf module (#1514). The project-level ``.claude/skills``,
``.claude/commands`` and ``.claude/scripts`` trees checked into this source
repo are the ground truth a dispatched worker actually loads; the
``~/.claude/`` counterparts symlink into ``global-claude`` and are what an
*interactive* skill/command invocation resolves instead. ``.claude/scripts``
joined the tracked set after #2090, where a ``global-claude`` copy of
``prep_pr_state.py`` three versions behind this repo's silently stripped
``/prep-pr``'s gate-timeout ladder — exactly the drift this check exists to
name. This check re-derives the git-tracked file list via ``git ls-files``
inside the local source repo (resolved through ``_resolve_cw_source_path``),
maps each tracked path to its ``~/.claude/`` counterpart, and classifies each
into missing / content-differs / wrong-target symlink, aggregating the result
into one non-fatal ``CheckResult``. Detection only — no sync.

A git or registry install has no checkout. There the check compares every file
of the wheel's packaged skills bundle (``cw.skills_bundle.load_bundle``) with
``~/.claude``, names links into a checkout of another version and receipt files
cw no longer ships, and points at ``cw skills install`` (#4111). When a plain
install would refuse one of the drifting files, the remedy says which and why,
and names ``--force`` where that overrides the refusal (#4564). Leaf module — no
cross-``doctor`` dependencies beyond the install classifier.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import subprocess as _sp
import tomllib
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from cw._git import run_git
from cw.doctor._shared import CheckResult
from cw.doctor.versions import (
    _CW_PACKAGE_NAME,
    _classify_cw_install,
    _InstallKind,
    _resolve_cw_source_path,
)
from cw.exceptions import CwError
from cw.skills_bundle import is_project_scoped, load_bundle, read_exclusions
from cw.skills_install import REASON_PARENT_LINK, preview_refusals, read_receipt

if TYPE_CHECKING:
    from cw.doctor.versions import CwInstall
    from cw.skills_bundle import SkillsBundle

logger = logging.getLogger(__name__)


class _DriftCategory(StrEnum):
    """One tracked file's drift classification against its _CLAUDE_HOME counterpart."""

    MISSING = "missing"
    DIFFERS = "differs"
    # Counterpart is a symlink whose resolved target is NOT the tracked repo
    # path (a symlink resolving TO the tracked repo path is the expected
    # steady state under a symlink install and is not drift — see _classify).
    SYMLINK = "symlink"


# Home-tree root that repo-tracked .claude/skills and .claude/commands are
# compared against — a module-level Path.home()-derived constant, patched in
# tests via monkeypatch.setattr("cw.doctor.skills_drift._CLAUDE_HOME", ...).
_CLAUDE_HOME = Path.home() / ".claude"

# Check name for the repo-tracked-vs-global skills/commands drift detector.
_CHECK_NAME = "skills-commands-drift"

# Repo-relative roots whose git-tracked contents are compared against
# _CLAUDE_HOME. Each entry's final path segment is also its _CLAUDE_HOME
# subdirectory name (".claude/skills" -> _CLAUDE_HOME / "skills").
_TRACKED_ROOTS = (".claude/skills", ".claude/commands", ".claude/scripts")

# Bounds the number of example paths named in the aggregated detail string,
# so a large drift set doesn't dump every filename (tests/test_doctor_skills_
# drift.py::test_examples_bounded_not_all_39).
_MAX_EXAMPLES = 3

# Timeout (seconds) for the git subprocess call.
_GIT_TIMEOUT = 10

# How many parents above a command-doc link target are searched for the
# checkout's pyproject.toml (#3579). Bounded so a stray link cannot walk to /.
_CHECKOUT_WALK_DEPTH = 6

# Remedy for release-install drift that a plain install does not refuse.
_RELEASE_REMEDY = "Run: cw skills install"

# Tracked root -> repo-relative path of the installer's exclusion list for it.
# Entries name paths relative to the root (``check_imports.py`` or
# ``utils/foo.py``). Both scripts/install-skills.sh and this check read the
# same file — see #1535 — so a never-installed-globally entry is not reported
# as missing here. Commands are excluded by frontmatter instead
# (``project-scope: true``, see ``cw.skills_bundle.is_project_scoped``).
_EXCLUSION_FILES = {
    ".claude/scripts": "scripts/excluded-scripts.txt",
}

# Tracked root whose project-scoped docs are never installed globally.
_SCOPED_ROOT = ".claude/commands/"


def _is_excluded(repo_relpath: str, exclusions: dict[str, frozenset[str]]) -> bool:
    """True when *repo_relpath* is listed in its root's installer exclusion set."""
    for root, names in exclusions.items():
        prefix = f"{root}/"
        if repo_relpath.startswith(prefix) and repo_relpath[len(prefix) :] in names:
            return True
    return False


def _git_tracked_paths(source_path: Path) -> list[str] | None:
    """Return git-tracked paths under _TRACKED_ROOTS in *source_path*.

    Returns None on git-run failure (binary missing, non-zero exit, timeout).
    """
    try:
        proc = run_git(
            ["-C", str(source_path), "ls-files", *_TRACKED_ROOTS],
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT,
        )
    except (FileNotFoundError, _sp.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line]


def _counterpart_path(repo_relpath: str) -> Path:
    """Map a repo-relative tracked path to its _CLAUDE_HOME counterpart.

    ``.claude/skills/<rel>`` -> ``_CLAUDE_HOME / "skills" / <rel>`` and
    ``.claude/commands/<rel>`` -> ``_CLAUDE_HOME / "commands" / <rel>`` via a
    plain prefix strip.
    """
    for root in _TRACKED_ROOTS:
        prefix = f"{root}/"
        if repo_relpath.startswith(prefix):
            leaf_dir = root.rsplit("/", 1)[-1]
            rel = repo_relpath[len(prefix) :]
            return _CLAUDE_HOME / leaf_dir / rel
    # git ls-files was scoped to _TRACKED_ROOTS, so this shouldn't happen —
    # degrade gracefully rather than raise.
    return _CLAUDE_HOME / repo_relpath


def _classify(repo_path: Path, counterpart: Path) -> _DriftCategory | None:
    """Classify one tracked file's drift state, or None when it matches.

    Symlink resolution comes first: a counterpart symlink whose resolved
    target equals the tracked repo path is the expected steady state under
    a symlink install and is not drift. A symlink resolving anywhere else
    (including a broken link) is drift, classified SYMLINK ("wrong target").
    """
    if counterpart.is_symlink():
        if counterpart.resolve() == repo_path.resolve():
            return None
        return _DriftCategory.SYMLINK
    if not counterpart.exists():
        return _DriftCategory.MISSING
    if repo_path.read_bytes() != counterpart.read_bytes():
        return _DriftCategory.DIFFERS
    return None


def _build_detail(
    total: int, missing: list[str], differs: list[str], symlink: list[str]
) -> str:
    """Build the aggregated, example-bounded detail string for a drifting run."""
    parts = []
    if missing:
        parts.append(f"{len(missing)} missing")
    if differs:
        parts.append(f"{len(differs)} differ")
    if symlink:
        parts.append(f"{len(symlink)} symlink")
    examples = (missing + differs + symlink)[:_MAX_EXAMPLES]
    return f"{', '.join(parts)} of {total} tracked (e.g. {', '.join(examples)})"


def _check_skills_commands_drift() -> CheckResult:
    """Compare repo-tracked .claude/{skills,commands,scripts} against ~/.claude.

    Non-local (git or registry) cw installs have no source repo to diff
    against, so they are checked by ``_check_release_install_skills`` instead:
    every file of the wheel's packaged skills bundle and the version of any
    checkout the links point into (#3579, #4111). Detection only. Silent-skips
    (ok=True, warn=False) when _CLAUDE_HOME/skills doesn't exist at all.
    Warns (ok=True, warn=True) when git ls-files fails, or when one or more
    tracked files are missing, content-differs, or is a symlink
    pointing somewhere other than the tracked repo path. Project-scoped
    commands (frontmatter ``project-scope: true``) and scripts listed in the
    installer's exclusion file (_EXCLUSION_FILES) are never installed
    globally, so they are excluded from tracking before classification.
    """
    source_path = _resolve_cw_source_path()
    if isinstance(source_path, CheckResult):
        return _check_release_install_skills(_classify_cw_install())

    claude_skills = _CLAUDE_HOME / "skills"
    if not claude_skills.exists():
        return CheckResult(
            _CHECK_NAME,
            ok=True,
            warn=False,
            detail=f"{claude_skills} not found; skipping drift check",
        )

    tracked = _git_tracked_paths(source_path)
    if tracked is None:
        return CheckResult(
            _CHECK_NAME,
            ok=True,
            warn=True,
            detail=f"could not list git-tracked files under {source_path}",
        )

    exclusions = {
        root: read_exclusions(source_path / relpath)
        for root, relpath in _EXCLUSION_FILES.items()
    }
    tracked = [
        relpath
        for relpath in tracked
        if not _is_excluded(relpath, exclusions)
        and not (
            relpath.startswith(_SCOPED_ROOT)
            and is_project_scoped(source_path / relpath)
        )
    ]

    missing: list[str] = []
    differs: list[str] = []
    symlink: list[str] = []
    for relpath in tracked:
        category = _classify(source_path / relpath, _counterpart_path(relpath))
        if category == _DriftCategory.MISSING:
            missing.append(relpath)
        elif category == _DriftCategory.DIFFERS:
            differs.append(relpath)
        elif category == _DriftCategory.SYMLINK:
            symlink.append(relpath)

    if not missing and not differs and not symlink:
        return CheckResult(
            _CHECK_NAME,
            ok=True,
            warn=False,
            detail=f"{len(tracked)}/{len(tracked)} match",
        )

    return CheckResult(
        _CHECK_NAME,
        ok=True,
        warn=True,
        detail=_build_detail(
            total=len(tracked), missing=missing, differs=differs, symlink=symlink
        ),
    )


def _classify_release_doc(ref: Path, counterpart: Path) -> _DriftCategory | None:
    """Classify one shipped file against its ~/.claude counterpart.

    Unlike ``_classify``, a symlink counterpart is compared by bytes: a release
    install's links point into a checkout, which is the expected steady state,
    so their target path is not drift. ``Path.exists`` follows symlinks, so a
    dangling link reads as MISSING. A counterpart that cannot be read (a
    directory in the way, no read permission) is DIFFERS: the check stays an
    advisory warning that names the path rather than aborting the doctor run.
    """
    if not counterpart.exists():
        return _DriftCategory.MISSING
    try:
        if ref.read_bytes() != counterpart.read_bytes():
            return _DriftCategory.DIFFERS
    except OSError:
        return _DriftCategory.DIFFERS
    return None


def _linked_checkout_version(counterpart: Path) -> str | None:
    """Return the ``claude-workspace`` version of the checkout a link targets.

    Only symlinks carry a checkout. Walks up at most ``_CHECKOUT_WALK_DEPTH``
    parents from the resolved target to the nearest ``pyproject.toml``. Returns
    None when nothing usable is found or when the file cannot be read or parsed.
    """
    if not counterpart.is_symlink():
        return None
    try:
        target = counterpart.resolve()
        for parent in target.parents[:_CHECKOUT_WALK_DEPTH]:
            pyproject = parent / "pyproject.toml"
            if not pyproject.is_file():
                continue
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            project = data.get("project")
            if not isinstance(project, dict) or project.get("name") != _CW_PACKAGE_NAME:
                return None
            version = project.get("version")
            return version if isinstance(version, str) else None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return None


def _examples(names: list[str]) -> str:
    """Render at most ``_MAX_EXAMPLES`` sorted names, then ``, +N more``."""
    ordered = sorted(names)
    shown = ", ".join(ordered[:_MAX_EXAMPLES])
    extra = len(ordered) - _MAX_EXAMPLES
    return f"{shown}, +{extra} more" if extra > 0 else shown


def _skip(detail: str) -> CheckResult:
    return CheckResult(_CHECK_NAME, ok=True, warn=False, detail=detail)


def _shipped_findings(
    version: str, bundle: SkillsBundle
) -> tuple[list[str], list[str]]:
    """Classify every shipped file into missing, differs or version-mismatched.

    Returns the findings and the relpaths of the drifting files.
    A file inside a linked skill directory is not itself a link, so the
    checkout-version probe is handed the entry link when there is one.
    """
    total = len(bundle.assets)
    missing: list[str] = []
    differs: list[str] = []
    mismatch: list[str] = []
    mismatched_relpaths: list[str] = []
    for asset in bundle.assets:
        counterpart = _CLAUDE_HOME / asset.relpath
        category = _classify_release_doc(asset.source, counterpart)
        if category == _DriftCategory.MISSING:
            missing.append(asset.relpath)
        elif category == _DriftCategory.DIFFERS:
            differs.append(asset.relpath)
        else:
            entry = _CLAUDE_HOME / asset.entry
            linked = _linked_checkout_version(
                entry if entry.is_symlink() else counterpart
            )
            if linked is not None and linked != version:
                mismatch.append(f"{asset.relpath}@{linked}")
                mismatched_relpaths.append(asset.relpath)
    findings: list[str] = []
    if missing:
        findings.append(
            f"{len(missing)} of {total} shipped files missing from "
            f"{_CLAUDE_HOME} ({_examples(missing)})"
        )
    if differs:
        findings.append(
            f"{len(differs)} of {total} shipped files differ from the copy in "
            f"installed cw {version} ({_examples(differs)})"
        )
    if mismatch:
        findings.append(
            f"{len(mismatch)} of {total} shipped files link into a checkout whose "
            f"version differs from installed cw {version} ({_examples(mismatch)})"
        )
    return findings, [*missing, *differs, *mismatched_relpaths]


def _stale_finding(bundle: SkillsBundle) -> tuple[str | None, list[str]]:
    """Name receipt files cw wrote that it no longer ships and that still exist.

    Returns the finding, or None, and the relpaths of those files.
    """
    receipt = read_receipt(_CLAUDE_HOME)
    if receipt is None:
        return None, []
    shipped = {asset.relpath for asset in bundle.assets}
    stale = [
        relpath
        for relpath in receipt.files
        if relpath not in shipped and os.path.lexists(_CLAUDE_HOME / relpath)
    ]
    if not stale:
        return None, []
    finding = (
        f"{len(stale)} files from cw {receipt.cw_version} are no longer shipped "
        f"({_examples(stale)})"
    )
    return finding, stale


def _release_remedy(bundle: SkillsBundle, drifting: list[str]) -> str:
    """Return the command that clears *drifting*, naming what a plain run refuses.

    A refusal counts only when it covers a drifting file: the file itself, or
    the skill directory above it. The check stays advisory, so a preview that
    cannot read ``~/.claude`` falls back to the plain remedy.
    """
    try:
        refusals = preview_refusals(_CLAUDE_HOME, bundle)
    except (OSError, CwError) as exc:
        logger.debug("skills drift: cannot preview install refusals: %s", exc)
        return _RELEASE_REMEDY
    forceable: list[str] = []
    not_forceable: list[str] = []
    for refusal in refusals:
        if not any(PurePosixPath(d).is_relative_to(refusal.path) for d in drifting):
            continue
        group = not_forceable if refusal.reason == REASON_PARENT_LINK else forceable
        group.append(f"{refusal.path}: {refusal.reason}")
    sentences: list[str] = []
    if not_forceable:
        sentences.append(
            f"--force does not override {len(not_forceable)} refusal(s) "
            f"({_examples(not_forceable)})."
        )
    if forceable:
        sentences.append(
            f"Plain cw skills install refuses {len(forceable)} path(s) "
            f"({_examples(forceable)}); --force overwrites or removes them after "
            f"backing each current copy up. {_RELEASE_REMEDY} --force"
        )
    else:
        sentences.append(_RELEASE_REMEDY)
    return " ".join(sentences)


def _check_release_install_skills(install: CwInstall) -> CheckResult:
    """Check a git or registry install's ``~/.claude`` against its bundle.

    Every file of the packaged bundle is compared by bytes (a link into a
    checkout is followed); links into a checkout of another version and stale
    receipt files are named. Findings warn and name ``cw skills install``, with
    ``--force`` and the reason when a plain run would refuse a drifting file;
    nothing is synced (#3579, #4111, #4564).
    """
    if install.kind is _InstallKind.MALFORMED:
        return _skip("malformed direct_url.json; skipping source check")
    try:
        version = importlib.metadata.version(_CW_PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return _skip("package metadata not found; skipping skills check")

    bundle = load_bundle()
    if bundle is None:
        return CheckResult(
            _CHECK_NAME,
            ok=True,
            warn=True,
            detail=(
                f"cannot verify skills: installed cw {version} carries no "
                "packaged skills; reinstall cw"
            ),
        )

    findings, drifting = _shipped_findings(version, bundle)
    stale, stale_relpaths = _stale_finding(bundle)
    if stale is not None:
        findings.append(stale)
    if not findings:
        total = len(bundle.assets)
        return _skip(f"{total} of {total} shipped files match installed cw {version}")
    remedy = _release_remedy(bundle, [*drifting, *stale_relpaths])
    return CheckResult(
        _CHECK_NAME,
        ok=True,
        warn=True,
        detail=f"{'; '.join(findings)}. {remedy}",
    )
