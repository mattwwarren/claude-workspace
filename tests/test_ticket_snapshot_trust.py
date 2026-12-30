"""The per-comment trust report of ``cw ticket snapshot`` (RFC 0028 H1, #4599)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.gh import AGENT_COMMENT_MARKER, PIPELINE_FIXED_HEADERS
from cw.gh.issues import PLAN_APPROVED_AUDIT_PREFIX
from cw.ticket_snapshot import Purpose, SnapshotContext, bound_comments
from cw.ticket_snapshot._trust import GRANT_PURPOSES, build_trust_report
from tests._shared.ticket_context import make_comment, make_snapshot_from

if TYPE_CHECKING:
    from collections.abc import Collection

    from cw.ticket_snapshot import SnapshotComment

OPERATOR = "operator"
GITHUB = SnapshotContext(operator_ids=(OPERATOR,), github=True)
OTHER = SnapshotContext(operator_ids=(OPERATOR,), holds_claims=False)
BOTH = pytest.mark.parametrize("ctx", [GITHUB, OTHER], ids=["github", "other"])
SPEC_PLAN = "<!-- plan-spec-reviewed: 2026-12-28 v1 -->\nplan text"
SOUNDNESS_PLAN = "<!-- plan-soundness-reviewed: 2026-12-28 v1 -->\nplan text"
RESOLUTIONS = f"R1: do X\n{RESOLUTIONS_MARKER}"
RESOLUTIONS_GRANT = ["preflight_resolutions"]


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


def _reason(entry: dict[str, Any], purpose: Purpose) -> str:
    return str(entry["bindings"][purpose.value]["reason"])


# --- shape ---


@BOTH
def test_entry_keys_and_order(ctx: SnapshotContext) -> None:
    report = _report(make_comment("b"), make_comment("a"), ctx=ctx)
    assert report["purposes"] == [purpose.value for purpose in Purpose]
    assert [entry["id"] for entry in report["comments"]] == ["b", "a"]
    entry = report["comments"][0]
    assert set(entry) == {
        "id",
        "agent_authored",
        "author_conflict",
        "pipeline_header",
        "plan_of_record",
        "holds",
        "grants",
        "bindings",
    }
    assert set(entry["bindings"]) == set(report["purposes"])


def test_operator_ids_configured_follows_the_context() -> None:
    assert _report(ctx=OTHER)["operator_ids_configured"] is True
    assert _report(ctx=SnapshotContext())["operator_ids_configured"] is False


@BOTH
def test_binds_is_what_the_evaluator_binds_and_the_reason_agrees(
    ctx: SnapshotContext,
) -> None:
    comments = [
        make_comment("op"),
        make_comment("stranger", author_id="stranger"),
        make_comment("anon", author_id=None),
        make_comment("conflict", author_conflict=True),
        make_comment("agent", agent_authored=True),
        make_comment("blank", body=" "),
        make_comment("plan", body=SPEC_PLAN),
        make_comment("claimed", body=RESOLUTIONS_MARKER),
    ]
    snapshot = make_snapshot_from(comments)
    for hold in (False, True):
        report = _report(*comments, ctx=ctx, claimed=["claimed"], hold=hold)
        for purpose in Purpose:
            results = {
                entry["id"]: entry["bindings"][purpose.value]
                for entry in report["comments"]
            }
            bound = {
                str(row["id"])
                for row in bound_comments(
                    snapshot,
                    ctx,
                    purpose,
                    claimed_ids=["claimed"],
                    claim_hold=hold,
                )
            }
            assert {key for key, value in results.items() if value["binds"]} == bound
            for result in results.values():
                assert result["binds"] == (result["reason"] == "bound")


def test_two_comments_sharing_an_id_are_reported_separately() -> None:
    first, second = _report(
        make_comment("dup"), make_comment("dup", author_id=None), ctx=OTHER
    )["comments"]
    assert _reason(first, Purpose.OPERATOR_TEXT) == "bound"
    assert _reason(second, Purpose.OPERATOR_TEXT) == "author_id_missing"


def test_a_conflicted_comment_binds_nowhere_off_github() -> None:
    entry = _entry(make_comment(author_conflict=True), ctx=OTHER)
    assert entry["author_conflict"] is True
    reasons = {name: result["reason"] for name, result in entry["bindings"].items()}
    # The resolutions rule names what the comment is before who wrote it.
    assert reasons.pop("constraints") == "not_resolutions"
    assert reasons.pop("preflight_resolutions") == "not_resolutions"
    assert set(reasons.values()) == {"author_conflict"}
    marked = make_comment(author_conflict=True, body=RESOLUTIONS_MARKER)
    entry = _entry(marked, ctx=OTHER)
    assert {result["reason"] for result in entry["bindings"].values()} == {
        "author_conflict"
    }


# --- what holds ---


@pytest.mark.parametrize(
    ("ctx", "comment", "reason"),
    [
        (SnapshotContext(), make_comment(), "no_operator_ids"),
        (OTHER, make_comment(author_id=None), "author_id_missing"),
        (OTHER, make_comment(author_id="stranger"), "author_not_operator"),
        (OTHER, make_comment(author_conflict=True), "author_conflict"),
    ],
)
def test_an_unmatched_author_still_holds_off_github_and_grants_nothing(
    ctx: SnapshotContext, comment: SnapshotComment, reason: str
) -> None:
    entry = _entry(comment, ctx=ctx)
    assert _reason(entry, Purpose.OPERATOR_TEXT) == reason
    assert entry["holds"] is True
    assert entry["grants"] == []


@pytest.mark.parametrize("ctx", [GITHUB, OTHER, SnapshotContext()])
def test_agent_authored_never_holds(ctx: SnapshotContext) -> None:
    for author_id in (OPERATOR, "stranger"):
        comment = make_comment(author_id=author_id, agent_authored=True)
        assert _entry(comment, ctx=ctx)["holds"] is False


@BOTH
def test_a_blank_comment_does_not_hold(ctx: SnapshotContext) -> None:
    assert _entry(make_comment(body=" "), ctx=ctx)["holds"] is False


@BOTH
@pytest.mark.parametrize("body", [SPEC_PLAN, SOUNDNESS_PLAN])
def test_each_sign_off_marker_makes_a_plan_of_record_that_grants_nothing(
    body: str, ctx: SnapshotContext
) -> None:
    entry = _entry(make_comment(body=body), ctx=ctx)
    assert entry["plan_of_record"] is True
    assert entry["holds"] is False
    assert entry["grants"] == []


@BOTH
@pytest.mark.parametrize("header", PIPELINE_FIXED_HEADERS)
@pytest.mark.parametrize("author_id", [OPERATOR, "stranger"])
def test_a_pipeline_header_comment_neither_holds_nor_grants_as_an_operator(
    author_id: str, header: str, ctx: SnapshotContext
) -> None:
    entry = _entry(make_comment(body=f"{header}\ntext", author_id=author_id), ctx=ctx)
    assert entry["pipeline_header"] is True
    assert entry["holds"] is False
    assert entry["grants"] == []


# --- grants ---


def test_only_the_resolutions_comment_is_a_grant_purpose() -> None:
    assert {purpose.value for purpose in Purpose} == {
        "operator_text",
        "constraints",
        "preflight_resolutions",
    }
    assert GRANT_PURPOSES == (Purpose.PREFLIGHT_RESOLUTIONS,)


@BOTH
@pytest.mark.parametrize(
    "body",
    [
        "approved",
        "approve plan " + "a" * 64,
        "1. use the first option",
        "<!-- voided-review-findings -->",
        PLAN_APPROVED_AUDIT_PREFIX + ": " + "a" * 64 + " -->",
    ],
)
def test_an_operator_comment_holds_and_grants_nothing(
    body: str, ctx: SnapshotContext
) -> None:
    """No approval, answer, waiver or void comes from a comment (#4654)."""
    entry = _entry(make_comment(body=body), ctx=ctx)
    assert entry["grants"] == []
    assert entry["holds"] is True


@BOTH
def test_a_resolutions_comment_grants(ctx: SnapshotContext) -> None:
    entry = _entry(make_comment(body=RESOLUTIONS), ctx=ctx)
    assert entry["grants"] == RESOLUTIONS_GRANT


@BOTH
def test_a_claimed_resolutions_comment_holds_without_granting(
    ctx: SnapshotContext,
) -> None:
    entry = _entry(make_comment("c", body=RESOLUTIONS), ctx=ctx, claimed=["c"])
    assert entry["holds"] is True
    assert entry["grants"] == []
    assert _reason(entry, Purpose.OPERATOR_TEXT) == "bound"


def test_a_held_claim_withholds_the_grant_on_github_only() -> None:
    comment = make_comment(body=RESOLUTIONS)
    assert _entry(comment, ctx=GITHUB, hold=True)["grants"] == []
    assert _entry(comment, ctx=OTHER, hold=True)["grants"] == RESOLUTIONS_GRANT


@BOTH
def test_an_unreadable_row_withholds_every_grant_and_keeps_what_holds(
    ctx: SnapshotContext,
) -> None:
    entry = _entry(make_comment(body=RESOLUTIONS_MARKER), ctx=ctx, readable=False)
    assert entry["grants"] == []
    assert entry["holds"] is True
    for purpose in Purpose:
        expected = "undetermined" if purpose in GRANT_PURPOSES else "bound"
        assert _reason(entry, purpose) == expected


# --- the pre-flight resolutions comment and body (RFC 0028 C1a, #4653) ---

UNSET = SnapshotContext(operator_ids=(OPERATOR,), holds_claims=True)


@pytest.mark.parametrize(
    ("comment", "kwargs", "reason"),
    [
        (
            make_comment("c", body=RESOLUTIONS, author_association="NONE"),
            {},
            "author_untrusted",
        ),
        (
            make_comment("c", body=RESOLUTIONS, author_association=None),
            {},
            "association_unknown",
        ),
        (
            make_comment(
                "c", body=f"{RESOLUTIONS}\n{AGENT_COMMENT_MARKER}", agent_authored=True
            ),
            {},
            "agent_authored",
        ),
        (make_comment("c", body=RESOLUTIONS), {"claimed": ["c"]}, "claimed"),
        (make_comment("c", body=RESOLUTIONS), {"hold": True}, "claim_held"),
        (make_comment("c", body=RESOLUTIONS), {"readable": False}, "undetermined"),
    ],
)
def test_the_new_grant_is_refused_with_its_reason(
    comment: SnapshotComment, kwargs: dict[str, Any], reason: str
) -> None:
    entry = _entry(comment, ctx=GITHUB, **kwargs)
    assert "preflight_resolutions" not in entry["grants"]
    assert _reason(entry, Purpose.PREFLIGHT_RESOLUTIONS) == reason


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
def test_the_body_keys_say_whether_and_why(
    ctx: SnapshotContext, association: str | None, reason: str
) -> None:
    report = build_trust_report(
        make_snapshot_from([], body="no marker", author_association=association),
        ctx,
        claimed_ids=frozenset(),
        claim_hold=True,
        readable=False,
    )
    assert report["body_resolutions_reason"] == reason
    assert report["body_resolutions_bind"] is (reason == "bound")
