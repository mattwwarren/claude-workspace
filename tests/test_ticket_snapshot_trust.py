"""The per-comment trust report of ``cw ticket snapshot`` (RFC 0028 C1c, #4646)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.gh import AGENT_COMMENT_MARKER, PIPELINE_FIXED_HEADERS
from cw.gh.issues import PLAN_APPROVED_AUDIT_PREFIX
from cw.ticket_snapshot import Purpose, SnapshotContext, bound_comments
from cw.ticket_snapshot._trust import build_trust_report
from tests._shared.ticket_context import make_comment, make_snapshot_from

if TYPE_CHECKING:
    from collections.abc import Collection

    from cw.ticket_snapshot import SnapshotComment

OPERATOR = "operator"
GITHUB = SnapshotContext(operator_ids=(OPERATOR,), github=True)
OTHER = SnapshotContext(operator_ids=(OPERATOR,), holds_claims=False)
#: No tracker is declared: read through ``gh``, but not known to be GitHub.
UNSET = SnapshotContext(operator_ids=(OPERATOR,), holds_claims=True)
BOTH = pytest.mark.parametrize("ctx", [GITHUB, OTHER], ids=["github", "other"])
RESOLUTIONS = f"R1: do X\n{RESOLUTIONS_MARKER}"
SPEC_PLAN = f"<!-- plan-spec-reviewed: 2026-12-28 v1 -->\n{RESOLUTIONS}"
SOUNDNESS_PLAN = f"<!-- plan-soundness-reviewed: 2026-12-28 v1 -->\n{RESOLUTIONS}"


def _report(
    *comments: SnapshotComment,
    ctx: SnapshotContext,
    claimed: Collection[str] = (),
    hold: bool = False,
    readable: bool = True,
) -> dict[str, Any]:
    return build_trust_report(
        make_snapshot_from(comments),
        ctx,
        claimed_ids=frozenset(claimed),
        claim_hold=hold,
        readable=readable,
    )


def _entry(comment: SnapshotComment, **kwargs: Any) -> dict[str, Any]:
    (entry,) = _report(comment, **kwargs)["comments"]
    assert isinstance(entry, dict)
    return entry


@BOTH
def test_exact_keys_and_snapshot_order(ctx: SnapshotContext) -> None:
    report = _report(make_comment("b"), make_comment("a"), ctx=ctx)
    assert set(report) == {"body_resolutions_bind", "comments"}
    assert [entry["id"] for entry in report["comments"]] == ["b", "a"]
    for entry in report["comments"]:
        assert set(entry) == {"id", "binding", "reason"}


@BOTH
def test_binding_is_what_the_evaluator_binds(ctx: SnapshotContext) -> None:
    comments = [
        make_comment("prose"),
        make_comment("marked", body=RESOLUTIONS),
        make_comment("untrusted", body=RESOLUTIONS, author_association="NONE"),
        make_comment("conflict", body=RESOLUTIONS, author_conflict=True),
        make_comment("agent", body=RESOLUTIONS, agent_authored=True),
        make_comment("plan", body=SPEC_PLAN),
        make_comment("claimed", body=RESOLUTIONS),
    ]
    for hold in (False, True):
        report = _report(*comments, ctx=ctx, claimed=["claimed"], hold=hold)
        bound = {
            str(row["id"])
            for row in bound_comments(
                make_snapshot_from(comments),
                ctx,
                Purpose.PREFLIGHT_RESOLUTIONS,
                claimed_ids=["claimed"],
                claim_hold=hold,
            )
        }
        entries = report["comments"]
        assert {entry["id"] for entry in entries if entry["binding"]} == bound
        for entry in entries:
            assert entry["binding"] is (entry["reason"] == "bound")


def test_two_comments_sharing_an_id_are_reported_separately() -> None:
    entries = _report(
        make_comment("dup", body=RESOLUTIONS), make_comment("dup"), ctx=GITHUB
    )["comments"]
    assert entries == [
        {"id": "dup", "binding": True, "reason": "bound"},
        {"id": "dup", "binding": False, "reason": "not_resolutions"},
    ]


@BOTH
@pytest.mark.parametrize(
    "body",
    [
        "approved",
        "approve plan " + "a" * 64,
        "1. use the first option",
        "<!-- voided-review-findings -->",
        PLAN_APPROVED_AUDIT_PREFIX + ": " + "a" * 64 + " -->",
        " ",
    ],
)
def test_an_operator_comment_without_the_marker_never_binds(
    body: str, ctx: SnapshotContext
) -> None:
    """No approval, answer, waiver or void comes from a comment (#4654)."""
    entry = _entry(make_comment("c", body=body), ctx=ctx)
    assert entry == {"id": "c", "binding": False, "reason": "not_resolutions"}


@BOTH
@pytest.mark.parametrize(
    "body",
    [
        SPEC_PLAN,
        SOUNDNESS_PLAN,
        *(f"{header}\n{RESOLUTIONS}" for header in PIPELINE_FIXED_HEADERS),
    ],
)
def test_a_pipeline_written_comment_never_binds(
    body: str, ctx: SnapshotContext
) -> None:
    entry = _entry(make_comment(body=body), ctx=ctx)
    assert (entry["binding"], entry["reason"]) == (False, "pipeline_written")


@BOTH
def test_a_conflicted_author_never_binds(ctx: SnapshotContext) -> None:
    comment = make_comment(author_conflict=True, body=RESOLUTIONS)
    assert _entry(comment, ctx=ctx)["reason"] == "author_conflict"


@pytest.mark.parametrize(
    ("ctx", "association", "reason"),
    [
        (GITHUB, "OWNER", "bound"),
        (GITHUB, "NONE", "author_untrusted"),
        (GITHUB, None, "association_unknown"),
        (OTHER, None, "bound"),
        (UNSET, None, "association_unknown"),
        (SnapshotContext(), "OWNER", "association_unknown"),
    ],
)
def test_the_author_decides_for_a_comment_and_for_the_body(
    ctx: SnapshotContext, association: str | None, reason: str
) -> None:
    comment = make_comment("c", body=RESOLUTIONS, author_association=association)
    assert _entry(comment, ctx=ctx)["reason"] == reason
    report = build_trust_report(
        make_snapshot_from([], body="no marker", author_association=association),
        ctx,
        claimed_ids=frozenset(),
        claim_hold=True,
        readable=False,
    )
    # The body is the author's word alone: no claim or unreadable row changes it.
    assert report["body_resolutions_bind"] is (reason == "bound")


@BOTH
def test_an_agent_marked_comment_never_binds(ctx: SnapshotContext) -> None:
    comment = make_comment(
        body=f"{RESOLUTIONS}\n{AGENT_COMMENT_MARKER}", agent_authored=True
    )
    assert _entry(comment, ctx=ctx)["reason"] == "agent_authored"


@BOTH
def test_a_claimed_comment_never_binds(ctx: SnapshotContext) -> None:
    entry = _entry(make_comment("c", body=RESOLUTIONS), ctx=ctx, claimed=["c"])
    assert entry == {"id": "c", "binding": False, "reason": "claimed"}


def test_a_held_claim_withholds_binding_on_github_only() -> None:
    comment = make_comment(body=RESOLUTIONS)
    assert _entry(comment, ctx=GITHUB, hold=True)["reason"] == "claim_held"
    assert _entry(comment, ctx=OTHER, hold=True)["reason"] == "bound"


@BOTH
def test_an_unreadable_row_leaves_every_entry_undetermined(
    ctx: SnapshotContext,
) -> None:
    report = _report(
        make_comment("a", body=RESOLUTIONS), make_comment("b"), ctx=ctx, readable=False
    )
    assert report["comments"] == [
        {"id": "a", "binding": False, "reason": "undetermined"},
        {"id": "b", "binding": False, "reason": "undetermined"},
    ]
