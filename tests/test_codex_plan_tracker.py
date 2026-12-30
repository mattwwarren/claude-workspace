"""Tests for cw.codex_plan._tracker: the resume round's tracker read (#3464)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.codex_plan._tracker import (
    CLAIM_HOLD_FRICTION,
    SOURCE_NONE,
    TrackerObservation,
    body_resolutions_section,
    body_source,
    discover_hardening_resolutions,
    discover_resolutions_source,
    hardening_text,
    join_resolutions,
    observe_tracker,
    resolutions_section_text,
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
_MCP = SnapshotContext(operator_ids=("operator",), holds_claims=False)
_UNSET = SnapshotContext(operator_ids=("operator",), holds_claims=True)
_HINT = "the lookup may have failed, or check that tracking.primary.system is"
_MARKED = f"Resolutions\n{RESOLUTIONS_MARKER}\nR1: do X"
_RESOLUTIONS_BY_ANYONE = make_comment("r", body=_MARKED, author_id="anyone")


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
    def test_empty_operator_ids_still_read_the_resolutions(self) -> None:
        body = f"## Res\nR1: X\n{RESOLUTIONS_MARKER}\n"
        ctx = SnapshotContext(holds_claims=False)
        comment = make_comment("c1", body=_MARKED, author_id="anyone")
        observation = _observe(make_snapshot_from([comment]), ctx)
        assert discover_resolutions_source([], observation).current == "comment:c1"
        assert hardening_text(observation) == _MARKED
        observation = _observe(make_snapshot_from([comment], body=body), ctx)
        assert observation.body_binds
        assert discover_resolutions_source([], observation).current == body_source(body)
        assert hardening_text(observation) == body.strip()

    def test_body_sha_is_the_cw_body_sha_function(self) -> None:
        snapshot = make_snapshot_from([], body="the body\n\n")
        observation = _observe(snapshot, _GITHUB)
        assert observation.body_sha == compute_body_sha("the body\n\n")

    @pytest.mark.parametrize(
        "ctx",
        [_GITHUB, _MCP, SnapshotContext(holds_claims=False)],
        ids=["github", "mcp", "no-operator-ids"],
    )
    def test_the_fingerprint_names_no_comment(self, ctx: SnapshotContext) -> None:
        """Whoever commented, only the ticket body is compared (#4654)."""
        snapshot = make_snapshot_from(
            [make_comment("a"), make_comment("b", body=_MARKED)]
        )
        observation = _observe(snapshot, ctx)
        assert observation.fingerprint == (
            f"operator_comment=none|body_sha={compute_body_sha(snapshot.body)}"
        )

    def test_body_changed_compares_only_the_body_sha(self) -> None:
        observation = _observe(make_snapshot_from([]), _GITHUB)
        sha = observation.body_sha
        assert not observation.body_changed(observation.fingerprint)
        assert not observation.body_changed(f"operator_comment=IC_1|body_sha={sha}")
        assert observation.body_changed(f"operator_comment=none|body_sha={'0' * 64}")
        assert observation.body_changed(None)
        assert observation.body_changed("body_sha=zz")
        assert not _observe(None, _GITHUB).body_changed(None)

    def test_an_absent_snapshot_reads_nothing(self) -> None:
        observation = _observe(None, _GITHUB)
        assert observation == TrackerObservation()
        assert observation.fingerprint is None


class TestDiscover:
    def test_the_row_is_the_identity_and_the_hardening_is_still_found(self) -> None:
        snapshot = make_snapshot_from([make_comment("c7", body=_MARKED)])
        resolutions = [_resolution(1), _resolution(2, "do Y")]
        observation = _observe(snapshot, _GITHUB)
        found = discover_resolutions_source(resolutions, observation)
        assert found.current == operator_resolutions_source(resolutions)
        assert found.friction == ()
        assert discover_hardening_resolutions(observation).current == "comment:c7"
        assert hardening_text(observation) == _MARKED

    def test_a_row_keeps_every_friction_line_of_the_hardening(self) -> None:
        """An untrusted comment and body beside two that bind, and a hold."""
        snapshot = make_snapshot_from(
            [
                make_comment("a", body=_MARKED),
                make_comment("b", body=_MARKED),
                make_comment("bad", body=_MARKED, author_association="NONE"),
            ],
            body=f"## R\n{RESOLUTIONS_MARKER}\n",
            author_association="CONTRIBUTOR",
        )
        rows = [_resolution()]
        unbound = (
            "preflight-resolutions-unbound: bad reason=author_untrusted",
            "preflight-resolutions-unbound: body reason=author_untrusted",
        )
        found = discover_resolutions_source(rows, _observe(snapshot, _GITHUB))
        assert found.current == operator_resolutions_source(rows)
        assert found.friction[0].startswith("multi-marker: 2 resolution comments")
        assert found.friction[1:] == unbound
        held = discover_resolutions_source(rows, _observe(snapshot, _GITHUB, hold=True))
        assert held.friction == (CLAIM_HOLD_FRICTION, *unbound)

    @pytest.mark.parametrize("rows", [[], [_resolution()]], ids=["no-row", "row"])
    @pytest.mark.parametrize(
        ("ctx", "line"),
        [
            (
                _GITHUB,
                "preflight-resolutions-unread: no ticket snapshot; no ticket comment "
                "or body section binds this turn",
            ),
            (
                _MCP,
                "preflight-resolutions-unread: no ticket snapshot; no ticket comment "
                "binds this turn; the ticket body's marker section still binds",
            ),
        ],
        ids=["github", "declared"],
    )
    def test_no_snapshot_carries_the_unread_line(
        self, rows: list[OperatorResolution], ctx: SnapshotContext, line: str
    ) -> None:
        found = discover_resolutions_source(rows, _observe(None, ctx))
        assert found.current == operator_resolutions_source(rows)
        assert found.friction == (line,)

    def test_an_untrusted_body_falls_through_to_a_trusted_comment(self) -> None:
        body = f"## Res\nR1: X\n{RESOLUTIONS_MARKER}\n"
        comments = [make_comment("c1", body=_MARKED)]
        for association, suffix in (
            ("NONE", "author_untrusted"),
            (None, f"association_unknown; no author association recorded: {_HINT}"),
        ):
            snapshot = make_snapshot_from(
                comments, body=body, author_association=association
            )
            observation = _observe(snapshot, _GITHUB)
            found = discover_resolutions_source([], observation)
            assert found.current == "comment:c1"
            (line,) = found.friction
            assert line.startswith(
                f"preflight-resolutions-unbound: body reason={suffix}"
            )
            assert observation.body_association_unknown is (association is None)
            assert hardening_text(observation) == _MARKED

    def test_an_unmarked_untrusted_body_says_nothing(self) -> None:
        snapshot = make_snapshot_from([], author_association=None)
        observation = _observe(snapshot, _GITHUB)
        assert discover_resolutions_source([], observation).friction == ()
        assert not observation.body_association_unknown

    def test_only_the_agent_marker_line_silences_an_agent_comment(self) -> None:
        mirror = f"{_MARKED}\n{AGENT_COMMENT_MARKER}"
        snapshot = make_snapshot_from(
            [
                make_comment("mirror", body=mirror, agent_authored=True),
                make_comment("disclosed", body=_MARKED, agent_authored=True),
            ]
        )
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB))
        assert found.current == SOURCE_NONE
        assert found.friction == (
            "preflight-resolutions-unbound: disclosed reason=agent_authored",
        )

    def test_an_unset_tracker_binds_nothing_without_an_association(self) -> None:
        comment = make_comment("c1", body=_MARKED, author_association=None)
        found = discover_resolutions_source(
            [], _observe(make_snapshot_from([comment]), _UNSET)
        )
        assert found.current == SOURCE_NONE
        (line,) = found.friction
        assert _HINT in line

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

    def test_no_snapshot_without_a_row_is_undeterminable(self) -> None:
        assert discover_resolutions_source([], _observe(None, _GITHUB)).current is None


class TestJoinResolutions:
    def test_rows_alone_are_the_round_lines(self) -> None:
        rows = [_resolution(2, "do Y"), _resolution(1)]
        assert join_resolutions(rows, "") == "- Round 1: do X\n- Round 2: do Y"

    def test_the_hardening_alone_is_verbatim(self) -> None:
        assert join_resolutions([], "R1: X") == "R1: X"

    def test_both_put_the_rows_last_and_say_they_win(self) -> None:
        assert join_resolutions([_resolution()], "R1: X") == (
            "R1: X\n\nRow entries win point by point where they conflict with the "
            "above:\n\n- Round 1: do X"
        )

    def test_the_newest_of_two_comments_is_delivered(self) -> None:
        newer = f"R1: Y\n{RESOLUTIONS_MARKER}"
        snapshot = make_snapshot_from(
            [make_comment("a", body=_MARKED), make_comment("b", body=newer)]
        )
        assert hardening_text(_observe(snapshot, _GITHUB)) == newer

    def test_neither_is_empty(self) -> None:
        assert join_resolutions([], "") == ""
        read = _observe(make_snapshot_from([]), _GITHUB)
        assert resolutions_section_text([], "", read) == (
            "None: no pre-flight resolution binds this turn."
        )
        assert resolutions_section_text([], "R1: X", read) == "R1: X"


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
        untrusted = make_snapshot_from([], body=body, author_association="NONE")
        assert not source_observed("body:" + "0" * 64, _observe(untrusted, _GITHUB))

    def test_other_sources_and_unobserved(self) -> None:
        observation = _observe(make_snapshot_from([]), _GITHUB)
        assert not source_observed("row:1", observation)
        assert not source_observed("comment:A", TrackerObservation())


class TestReportedComments:
    """#4598: a comment a session reported posting never supplies authority."""

    def test_claimed_marker_is_never_the_resolutions_source(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        found = discover_resolutions_source(
            [], _observe(snapshot, _GITHUB, claimed=["IC_a"])
        )
        assert found.current == SOURCE_NONE

    @pytest.mark.parametrize(
        ("claimed", "hold"), [(["IC_a"], False), ([], True)], ids=["claimed", "held"]
    )
    def test_a_claimed_marker_is_still_observed_as_applied(
        self, claimed: list[str], hold: bool
    ) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        observation = _observe(snapshot, _GITHUB, claimed=claimed, hold=hold)
        assert observation.marker_comment_ids() == ["IC_a"]
        assert source_observed("comment:IC_a", observation)
        assert observation.resolutions_comments == ()
        assert observation.granting_marker_comment_ids() == []
        assert hardening_text(observation) == ""
        assert discover_resolutions_source([], observation).current == SOURCE_NONE
        # The hold has its own line; a claim is named as the reason.
        named = [line for line in observation.unbound if line[0] == "IC_a"]
        assert named == ([] if hold else [("IC_a", "claimed")])

    def test_claimed_newer_marker_does_not_hide_older_resolution(self) -> None:
        snapshot = make_snapshot_from(
            [make_comment("IC_a", body=_MARKED), make_comment("IC_b", body=_MARKED)]
        )
        found = discover_resolutions_source(
            [], _observe(snapshot, _GITHUB, claimed=["IC_b"])
        )
        assert found.current == "comment:IC_a"

    def test_only_resolutions_comments_may_direct_a_run(self) -> None:
        """An operator's plain comment settles nothing (#4654)."""
        snapshot = make_snapshot_from([make_comment("a"), _RESOLUTIONS_BY_ANYONE])
        for ctx in (_GITHUB, _MCP):
            assert _observe(snapshot, ctx).granting_marker_comment_ids() == ["r"]

    def test_hold_empties_the_resolutions_comments(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        observation = _observe(snapshot, _GITHUB, hold=True)
        assert observation.held
        assert observation.resolutions_comments == ()
        found = discover_resolutions_source([], observation)
        assert found.current == SOURCE_NONE
        assert any("posted-comment-id-unresolved" in line for line in found.friction)

    def test_hold_does_not_apply_off_github(self) -> None:
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)])
        observation = _observe(snapshot, _MCP, hold=True)
        assert not observation.held
        assert discover_resolutions_source([], observation).current == "comment:IC_a"

    def test_a_held_comment_is_named_beside_a_binding_body(self) -> None:
        body = f"# T\n\n## Res\nR1: X\n{RESOLUTIONS_MARKER}\n"
        snapshot = make_snapshot_from([make_comment("IC_a", body=_MARKED)], body=body)
        found = discover_resolutions_source([], _observe(snapshot, _GITHUB, hold=True))
        assert found.current == body_source(body)
        assert found.friction == (CLAIM_HOLD_FRICTION,)

    def test_hold_leaves_the_row_and_body_sources(self) -> None:
        body = f"# T\n\n## Res\nR1: X\n{RESOLUTIONS_MARKER}\n"
        snapshot = make_snapshot_from([], body=body)
        observation = _observe(snapshot, _GITHUB, hold=True)
        assert discover_resolutions_source([], observation).current == body_source(body)
        rows = [_resolution()]
        assert discover_resolutions_source(rows, observation).current == (
            operator_resolutions_source(rows)
        )
