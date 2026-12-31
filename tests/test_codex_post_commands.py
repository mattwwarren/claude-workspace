"""Tests for cw.codex_post_commands: what a codex session runs to post (#4602)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cw.codex_post_commands import post_commands, release_lines
from cw.models import Stage
from cw.models.gate_release import GateRelease

_POST = 'cw post-comment 4242 -c acme --body-file "$body"'
_EMIT = f'{_POST} --emit-only --out-dir "$out"'


def test_a_github_target_offers_the_direct_post_and_the_emit_only_path() -> None:
    text = post_commands("4242", "acme", github=True)
    assert f"```bash\n{_POST}\n```" in text
    assert "When the tracker is GitHub, or unset:" in text
    assert _EMIT in text


def test_a_target_off_github_is_never_offered_the_direct_post() -> None:
    text = post_commands("4242", "acme", github=False)
    assert f"{_POST}\n" not in text
    assert "When the tracker is GitHub" not in text
    assert _EMIT in text
    assert "your tracker's create-comment tool" in text


@pytest.mark.parametrize("github", [True, False])
def test_options_reach_every_post_command(github: bool) -> None:
    text = post_commands("4242", "acme", github=github, options=' --header "H"')
    posts = [line for line in text.splitlines() if "cw post-comment" in line]
    assert len(posts) == (2 if github else 1)
    assert all('-c acme --header "H" --body-file' in line for line in posts)


@pytest.mark.parametrize("github", [True, False])
def test_the_posted_id_is_recorded(github: bool) -> None:
    text = post_commands("4242", "acme", github=github)
    assert "cw ticket snapshot 4242 -c acme --json --posted-id <id>" in text
    assert "--from-json -" in text


def _release(recipe: str, from_stage: Stage) -> GateRelease:
    return GateRelease(
        recipe=recipe,
        from_stage=from_stage,
        session_id="s-1",
        predicate_snapshot={"tier": "small", "files": 3},
        released_at=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
    )


def test_a_release_line_names_the_recipe_the_time_and_the_values() -> None:
    lines = release_lines(
        [_release("clean-review", Stage.REVIEW)], from_stage=Stage.REVIEW
    )
    assert lines == [
        "- clean-review, released 2026-12-28T12:00:00+00:00, on "
        '{"files": 3, "tier": "small"}'
    ]


def test_only_the_releases_of_the_named_stage_get_a_line() -> None:
    releases = [_release("p", Stage.PLAN), _release("r", Stage.REVIEW)]
    (plan,) = release_lines(releases, from_stage=Stage.PLAN)
    assert plan.startswith("- p, released ")
    assert release_lines(releases, from_stage=Stage.IMPL) == []
