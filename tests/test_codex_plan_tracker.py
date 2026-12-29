"""Tests for cw.codex_plan._tracker: the resume round's tracker read (#3464)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.codex_plan._approval import APPROVAL_LINE, unbound_token_reason
from cw.codex_plan._tracker import (
    SOURCE_NONE,
    TrackerObservation,
    body_resolutions_section,
    body_source,
    discover_resolutions_source,
    observe_tracker,
    source_observed,
)
from cw.context_queue_metadata import operator_resolutions_source
from cw.gh import AGENT_COMMENT_MARKER
from cw.models.operator_resolution import OperatorResolution
from cw.plan_fingerprint import compute_body_sha
from cw.ticket_snapshot import SnapshotContext
from tests._shared.ticket_context import make_comment, make_snapshot_from

if TYPE_CHECKING:
    from collections.abc import Collection

    from cw.ticket_snapshot import TicketSnapshot

_GITHUB = SnapshotContext(github=True)
_MCP = SnapshotContext(github=False, operator_ids=("operator",))
_MARKED = f"Resolutions\n{RESOLUTIONS_MARKER}\nR1: do X"


def _observe(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    *,
    claimed: Collection[str] = (),
    hold: bool = False,
) -> TrackerObservation:
    return observe_tracker(
        snapshot, ctx, claimed_ids=frozenset(claimed), claim_hold=hold
    )


def _resolution(round_: int = 1, text: str = "do X") -> OperatorResolution:
    return OperatorResolution(
        text=text,
        recorded_at=datetime(2026, 11, 20, tzinfo=UTC),
        actor="operator",
        round=round_,
    )


class TestObserve:
    def test_operator_comment_ignores_pipeline_and_agent_comments(self) -> None:
        snapshot = make_snapshot_from(
            [
                make_comment("human", body="please do X"),
                make_comment(
                    "marked", body=f"hi\n{AGENT_COMMENT_MARKER}", agent_authored=True
                ),
                make_comment("fixed", body="## Pending Verification Scan\n\nA1"),
                make_comment("por", body="<!-- plan-spec-reviewed: x -->\nplan"),
                make_comment("selfdisc", body="x", agent_authored=True),
            ]
        )
        observation = _observe(snapshot, _GITHUB)
        assert observation.observed
        assert observation.operator_comment == "human"

    def test_operator_comment_is_none_when_no_comment_survives(self) -> None:
        snapshot = make_snapshot_from([make_comment("a", agent_authored=True)])
        observation = _observe(snapshot, _GITHUB)
        assert observation.operator_comment == SOURCE_NONE
        assert observation.fingerprint == (
            f"operator_comment=none|body_sha={compute_body_sha(snapshot.body)}"
        )

    def test_a_minimized_operator_comment_still_counts(self) -> None:
        snapshot = make_snapshot_from([make_comment("m", minimized=True)])
        assert _observe(snapshot, _GITHUB).operator_comment == "m"

    def test_non_github_rules_drop_foreign_and_conflicted_authors(self) -> None:
        snapshot = make_snapshot_from(
            [
                make_comment("ok"),
                make_comment("foreign", author_id="someone"),
                make_comment("conflict", author_conflict=True),
            ]
        )
        observation = _observe(snapshot, _MCP)
        assert [c["id"] for c in observation.comments] == ["ok"]

    def test_empty_operator_ids_observe_nothing(self) -> None:
        snapshot = make_snapshot_from([make_comment("ok")])
        observation = _observe(snapshot, SnapshotContext(github=False))
        assert observation == TrackerObservation(observed=False)
        assert observation.fingerprint is None

    def test_body_sha_is_the_cw_body_sha_function(self) -> None:
        snapshot = make_snapshot_from([], body="the body\n\n")
        observation = _observe(snapshot, _GITHUB)
        assert observation.body_sha == compute_body_sha("the body\n\n")

    def test_an_absent_snapshot_is_unobserved(self) -> None:
        assert _observe(None, _GITHUB) == TrackerObservation(observed=False)


class TestDiscover:
    def test_row_first_with_a_mirror_friction(self) -> None:
        snapshot = make_snapshot_from([make_comment("c7", body=_MARKED)])
        resolutions = [_resolution(1), _resolution(2, "do Y")]
        found = discover_resolutions_source(resolutions, _observe(snapshot, _GITHUB))
        assert found.current == operator_resolutions_source(resolutions)
        assert found.friction == (
            "resolutions-comment-ignored-as-mirror: comment c7 carries the preflight "
            "marker but the dev-queue row already holds operator_resolutions "
            "(round 2); record it with cw dev-queue resolve",
        )

    def test_the_row_channel_works_unobserved(self) -> None:
        resolutions = [_resolution()]
        found = discover_resolutions_source(
            resolutions, TrackerObservation(observed=False)
        )
        assert found.current == operator_resolutions_source(resolutions)
        assert found.friction == ()

    def test_multi_marker_newest_is_last_in_snapshot_order(self) -> None:
        snapshot = make_snapshot_from(
            [
                make_comment("old", body=_MARKED, created_at="2026-11-25T00:00:00Z"),
                make_comment("new", body=_MARKED, created_at="2026-11-01T00:00:00Z"),
            ]
        )
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB))
        assert found.current == "comment:new"
        (line,) = found.friction
        assert line.startswith("multi-marker: 2 resolution comments found")
        assert "newest (last in snapshot order) used" in line

    def test_one_marker_comment(self) -> None:
        snapshot = make_snapshot_from([make_comment("c1", body=_MARKED)])
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB))
        assert found.current == "comment:c1"
        assert found.friction == ()

    def test_body_over_comment_and_an_echo_does_not_trip(self) -> None:
        body = f"# Ticket\n\nText\n\n## Resolutions\nR1: X\n{RESOLUTIONS_MARKER}\n"
        snapshot = make_snapshot_from(
            [make_comment("a", body=_MARKED), make_comment("b", body=_MARKED)],
            body=body,
        )
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB))
        assert found.current == body_source(body)
        assert found.friction == ()

    def test_no_marker_is_none(self) -> None:
        snapshot = make_snapshot_from([make_comment("a")])
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB))
        assert found.current == SOURCE_NONE

    @pytest.mark.parametrize(
        "ctx", [_GITHUB, SnapshotContext(github=False)], ids=["absent", "unreadable"]
    )
    def test_unobserved_without_a_row_is_undeterminable(
        self, ctx: SnapshotContext
    ) -> None:
        snapshot = None if ctx.github else make_snapshot_from([])
        found = discover_resolutions_source([], _observe(snapshot, ctx))
        assert found.current is None


class TestBodySection:
    def test_from_the_last_heading_through_the_marker(self) -> None:
        body = f"# T\n\nintro\n\n## Res\n\nR1: X\n{RESOLUTIONS_MARKER}\ntrailing\n"
        assert (
            body_resolutions_section(body) == f"## Res\n\nR1: X\n{RESOLUTIONS_MARKER}"
        )
        digest = hashlib.sha256(
            f"## Res\n\nR1: X\n{RESOLUTIONS_MARKER}".encode()
        ).hexdigest()
        assert body_source(body) == f"body:{digest}"

    def test_without_a_heading_from_the_start(self) -> None:
        body = f"\nR1: X\n{RESOLUTIONS_MARKER}\n"
        assert body_resolutions_section(body) == f"R1: X\n{RESOLUTIONS_MARKER}"

    def test_without_the_marker(self) -> None:
        assert body_resolutions_section("# T\n") is None
        assert body_source("# T\n") is None


class TestSourceObserved:
    def test_comment_source(self) -> None:
        snapshot = make_snapshot_from(
            [make_comment("A", body=_MARKED), make_comment("x", body="plain")]
        )
        observation = _observe(snapshot, _GITHUB)
        assert source_observed("comment:A", observation)
        assert not source_observed("comment:x", observation)
        assert not source_observed("comment:gone", observation)

    def test_body_source(self) -> None:
        body = f"## R\n{RESOLUTIONS_MARKER}\n"
        observed = _observe(make_snapshot_from([], body=body), _GITHUB)
        gone = _observe(make_snapshot_from([], body="# T\n"), _GITHUB)
        assert source_observed("body:" + "0" * 64, observed)
        assert not source_observed("body:" + "0" * 64, gone)

    def test_other_sources_and_unobserved(self) -> None:
        observation = _observe(make_snapshot_from([]), _GITHUB)
        assert not source_observed("row:1", observation)
        assert not source_observed("comment:A", TrackerObservation(observed=False))


class TestReportedComments:
    """#4598: a comment a session reported posting never supplies authority."""

    @pytest.mark.parametrize("ctx", [_GITHUB, _MCP], ids=["github", "mcp"])
    def test_granting_comments_exclude_claimed_but_comments_keep_them(
        self, ctx: SnapshotContext
    ) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a"), make_comment("IC_b")])
        observation = _observe(snapshot, ctx, claimed=["IC_b"])
        assert [c["id"] for c in observation.comments] == ["IC_a", "IC_b"]
        assert [c["id"] for c in observation.granting_comments] == ["IC_a"]
        assert observation.operator_comment == "IC_b"
        assert observation.fingerprint == _observe(snapshot, ctx).fingerprint

    def test_claimed_marker_is_never_the_resolutions_source(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        found = discover_resolutions_source(
            [], _observe(snapshot, _GITHUB, claimed=["IC_a"])
        )
        assert found.current == SOURCE_NONE

    def test_claimed_newer_marker_does_not_hide_older_resolution(self) -> None:
        snapshot = make_snapshot_from(
            [make_comment("IC_a", body=_MARKED), make_comment("IC_b", body=_MARKED)]
        )
        found = discover_resolutions_source(
            [], _observe(snapshot, _GITHUB, claimed=["IC_b"])
        )
        assert found.current == "comment:IC_a"

    def test_hold_empties_granting_comments(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        observation = _observe(snapshot, _GITHUB, hold=True)
        assert observation.held
        assert observation.granting_comments == ()
        assert [c["id"] for c in observation.comments] == ["IC_a"]
        found = discover_resolutions_source([], observation)
        assert found.current == SOURCE_NONE
        assert any("posted-comment-id-unresolved" in line for line in found.friction)

    def test_hold_does_not_apply_off_github(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        observation = _observe(snapshot, _MCP, hold=True)
        assert not observation.held
        assert discover_resolutions_source([], observation).current == "comment:IC_a"

    def test_hold_leaves_the_row_and_body_sources(self) -> None:
        body = f"# T\n\n## Res\nR1: X\n{RESOLUTIONS_MARKER}\n"
        snapshot = make_snapshot_from([], body=body)
        observation = _observe(snapshot, _GITHUB, hold=True)
        assert discover_resolutions_source([], observation).current == body_source(body)
        rows = [_resolution()]
        assert discover_resolutions_source(rows, observation).current == (
            operator_resolutions_source(rows)
        )


class TestPipelineCommentsNeverGrant:
    """#4599: the helper and codex PLAN leave the same comments out of grants."""

    @pytest.mark.parametrize("ctx", [_GITHUB, _MCP], ids=["github", "mcp"])
    @pytest.mark.parametrize(
        "body",
        [
            "## Pending Verification Scan\n\nA1",
            "<!-- plan-spec-reviewed: x -->\nplan",
            "<!-- plan-soundness-reviewed: x -->\nplan",
        ],
        ids=["header", "plan-of-record", "soundness-only"],
    )
    def test_a_pipeline_comment_is_not_a_granting_comment(
        self, ctx: SnapshotContext, body: str
    ) -> None:
        snapshot = make_snapshot_from(
            [make_comment("c1"), make_comment("c2", body=body)]
        )
        observation = _observe(snapshot, ctx)
        assert [c["id"] for c in observation.granting_comments] == ["c1"]

    def test_a_soundness_only_comment_cannot_approve_but_still_counts(self) -> None:
        body = f"<!-- plan-soundness-reviewed: x -->\nwait\n\n{APPROVAL_LINE}\n"
        snapshot = make_snapshot_from([make_comment("c1", body=body)])
        observation = _observe(snapshot, _MCP)
        assert [c["id"] for c in observation.comments] == ["c1"]
        (entry,) = observation.authority_stream
        assert entry.operator
        assert not entry.approver


_TOKEN = f"ok\n\n{APPROVAL_LINE}\n"


class TestUnboundApprovalToken:
    """#4599: why a comment that carries the token could not approve."""

    def test_the_newest_token_comment_that_did_not_bind_gives_the_reason(self) -> None:
        snapshot = make_snapshot_from(
            [
                make_comment("a", body=_TOKEN, author_id=None),
                make_comment("b", body=_TOKEN, author_id="stranger"),
                make_comment("c", body="no token", author_id=None),
            ]
        )
        observation = _observe(snapshot, _MCP)
        assert observation.unapproving == (
            (_TOKEN, "author_id_missing"),
            (_TOKEN, "author_not_operator"),
            ("no token", "author_id_missing"),
        )
        assert unbound_token_reason(observation) == "author_not_operator"

    def test_an_approving_comment_is_not_recorded(self) -> None:
        snapshot = make_snapshot_from([make_comment("a", body=_TOKEN)])
        observation = _observe(snapshot, _MCP)
        assert observation.unapproving == ()
        assert unbound_token_reason(observation) is None

    def test_pipeline_and_agent_comments_are_not_recorded(self) -> None:
        """A park comment quotes the token; its author did not try to approve."""
        snapshot = make_snapshot_from(
            [
                make_comment(
                    "p", body=f"## Pending Verification Scan\n\n{_TOKEN}", author_id="x"
                ),
                make_comment("m", body=_TOKEN, author_id="x", agent_authored=True),
            ]
        )
        assert _observe(snapshot, _MCP).unapproving == ()

    @pytest.mark.parametrize(
        ("claimed", "hold", "reason"),
        [(["a"], False, "claimed"), ([], True, "claim_held")],
    )
    def test_claims_are_a_reason(
        self, claimed: list[str], hold: bool, reason: str
    ) -> None:
        ctx = SnapshotContext(github=True, operator_ids=("operator",))
        snapshot = make_snapshot_from([make_comment("a", body=_TOKEN)])
        observation = _observe(snapshot, ctx, claimed=claimed, hold=hold)
        assert unbound_token_reason(observation) == reason
