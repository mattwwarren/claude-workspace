"""One complete REVIEW directory supplies a round, including from a wheel."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock

import pytest

import cw
from cw import skills_bundle, stage_skill
from cw.skills_install import install_skills
from cw.stage_skill import StageSkillError, load_review_skill
from tests._shared.session_round import POSTING, SKILL, put_skill, replace_during_read
from tests._shared.workflow_text import _SKILLS_ROOT
from tests._skills_bundle_helpers import (
    data_dir_from_repo,
    make_checkout_install,
    make_data_dir,
    snapshot_tree,
)


@pytest.fixture
def roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path, Path]:
    work, home, checkout = (
        tmp_path / name for name in ("a repo", "a home", "cw source")
    )
    data = make_data_dir(
        tmp_path / "wheel data", commands={}, agents={}, skills={}, scripts={}
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(skills_bundle, "packaged_data_dir", lambda: data)
    checkout.mkdir()
    (checkout / "pyproject.toml").touch()
    monkeypatch.setattr(cw, "__file__", str(checkout / "src/cw/__init__.py"))
    return work, home / ".claude", data, checkout


def _check(work: Path, directory: Path) -> None:
    loaded = load_review_skill(work)
    assert loaded.entry_path == (directory / "SKILL.md").resolve()
    assert loaded.entry.encode() == (directory / "SKILL.md").read_bytes()
    assert loaded.posting.encode() == (directory / POSTING).read_bytes()


def test_precedence(roots: tuple[Path, Path, Path, Path]) -> None:
    work, home, data, checkout = roots
    installed = home.parent / "linked checkout"
    for root in (checkout / ".claude", data, installed / ".claude", work / ".claude"):
        directory = root / "skills" / SKILL
        put_skill(directory, str(root))
        if root == installed / ".claude":
            make_checkout_install(home, installed, (f"skills/{SKILL}",))
        _check(work, directory)


def test_no_copy(roots: tuple[Path, Path, Path, Path]) -> None:
    work, _, _, checkout = roots
    put_skill(checkout / ".claude/skills" / SKILL, "not cw")
    (checkout / "pyproject.toml").unlink()
    with pytest.raises(StageSkillError, match=r"REVIEW.*cw-stage-review"):
        load_review_skill(work)


@pytest.mark.parametrize("link", [True, False])
def test_broken_candidate_cannot_select_a_different_copy(
    roots: tuple[Path, Path, Path, Path], link: bool
) -> None:
    work, home, data, _ = roots
    put_skill(data / "skills" / SKILL, "valid")
    directory = home / "skills" / SKILL
    directory.parent.mkdir(parents=True)
    if link:
        directory.symlink_to("missing")
    else:
        directory.touch()
    with pytest.raises(StageSkillError, match=r"installed.*cw-stage-review"):
        load_review_skill(work)


def test_bundle_install(roots: tuple[Path, Path, Path, Path]) -> None:
    work, home, data, _ = roots
    shipped = data_dir_from_repo(data.parent / "full bundle")
    bundle = skills_bundle.load_bundle(shipped)
    assert bundle
    foreign = home / "skills/mine/SKILL.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"foreign")
    install_skills(home, bundle, cw_version="1.0", force=False)
    installed = home / "skills" / SKILL
    assert snapshot_tree(installed) == snapshot_tree(_SKILLS_ROOT / SKILL)
    assert foreign.read_bytes() == b"foreign"
    _check(work, installed)


@pytest.mark.parametrize("asset", ["SKILL.md", POSTING])
@pytest.mark.parametrize(
    "damage", ["missing", "blank", "encoding", "link", "read", "unknown"]
)
def test_bad_selected_asset(
    roots: tuple[Path, Path, Path, Path],
    asset: str,
    damage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work, home, *_ = roots
    put_skill(home / "skills" / SKILL, "valid")
    directory = work / ".claude/skills" / SKILL
    put_skill(directory, "selected")
    path = directory / asset
    if damage in {"missing", "link"}:
        path.unlink()
        if damage == "link":
            path.symlink_to("broken")
    elif damage == "read":
        original = stage_skill._read

        def fail(stream: BinaryIO) -> bytes:
            if Path(stream.name) == path:
                monkeypatch.setattr(
                    stream, "read", Mock(side_effect=PermissionError("read denied"))
                )
            return original(stream)

        monkeypatch.setattr(stage_skill, "_read", fail)
    else:
        path.write_bytes(
            {"blank": b" \n", "encoding": b"\xff", "unknown": b"{{unknown}}"}[damage]
        )
    with pytest.raises(StageSkillError, match=f"REVIEW.*worktree.*{asset}"):
        load_review_skill(work)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("---", "missing fence"),
        ("name: cw-stage-review", "name: other"),
        ("cw-stage-version: 1", "cw-stage-version: wrong"),
        ("cw-stage-version: 1", "cw-stage-version: 2"),
        ("cw-stage-version: 1", ""),
        ("{{role_files}}", ""),
        ("{{bindings}}", "{{unknown}}"),
        ("{{bindings}}", "{{bindings}}\nextra instruction"),
        ("{{references/posting.md}}", "{{references/posting.md}}" * 2),
        ("{{post_commands}}", ""),
    ],
)
def test_format(roots: tuple[Path, Path, Path, Path], old: str, new: str) -> None:
    work, home, *_ = roots
    directory = home / "skills" / SKILL
    put_skill(directory, "selected")
    asset = POSTING if old == "{{post_commands}}" else "SKILL.md"
    path = directory / asset
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    with pytest.raises(StageSkillError, match=f"installed.*{asset}"):
        load_review_skill(work)


@pytest.mark.parametrize("asset", [".", "SKILL.md", POSTING])
def test_changed_during_read(
    roots: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch, asset: str
) -> None:
    work, _, data, _ = roots
    put_skill(data / "skills" / SKILL, "fallback")
    fired = replace_during_read(monkeypatch, work.parent, asset)

    def unexpected() -> Path:
        pytest.fail("consulted a lower-priority source")

    monkeypatch.setattr(skills_bundle, "packaged_data_dir", unexpected)
    with pytest.raises(
        StageSkillError, match=r"installed.*changed during loading"
    ) as error:
        load_review_skill(work)
    changed = Path.home() / ".claude/skills" / SKILL / asset
    assert f"{changed} changed during loading" in str(error.value)
    assert fired == [asset]


def test_literals(roots: tuple[Path, Path, Path, Path]) -> None:
    work, _, data, _ = roots
    put_skill(data / "skills" / SKILL, "selected")
    skill = load_review_skill(work)
    value = "$1\n{{reviewed_sha}} {braces} \\1"
    result = skill.bind(
        ticket_id=value,
        client_name="client",
        reviewed_sha="abc",
        role_files="roles",
        snapshot="snapshot",
        reviewer_label="Reviewer",
        shard="",
        posts_rule="rule",
        post_commands="commands",
        bindings=value,
    )
    assert f"ticket `{value}`" in result
    assert result.rstrip().endswith(value)
