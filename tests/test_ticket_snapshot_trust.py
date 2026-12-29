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
TEXT_GRANTS = ["operator_grant", "voided_and_settle", "approval_token"]


def _report(
    *comments: SnapshotComment,
    ctx: SnapshotContext,
    claimed: Collection[str] = (),
    hold: bool = False,
    readable: bool = True,
    gh_login: str | None = OPERATOR,
) -> dict[str, Any]:
    return build_trust_report(
        make_snapshot_from(comments),
        ctx,
        claimed_ids=frozenset(claimed),
        claim_hold=hold,
        readable=readable,
        gh_login=gh_login,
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
                    gh_login=OPERATOR,
                )
            }
            assert {key for key, value in results.items() if value["binds"]} == bound
            for result in results.values():
                assert result["binds"] == (result["reason"] == "bound")


def test_two_comments_sharing_an_id_are_reported_separately() -> None:
    first, second = _report(
        make_comment("dup"), make_comment("dup", author_id=None), ctx=OTHER
    )["comments"]
    assert first["grants"] == TEXT_GRANTS
    assert second["grants"] == []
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
@pytest.mark.parametrize("header", PIPELINE_FIXED_HEADERS)
@pytest.mark.parametrize("author_id", [OPERATOR, "stranger"])
def test_a_pipeline_header_comment_neither_holds_nor_grants_as_an_operator(
    author_id: str, header: str, ctx: SnapshotContext
) -> None:
    entry = _entry(make_comment(body=f"{header}\ntext", author_id=author_id), ctx=ctx)
    assert entry["pipeline_header"] is True
    assert entry["holds"] is False
    assert not {"operator_grant", "approval_token"} & set(entry["grants"])


@BOTH
@pytest.mark.parametrize(
    ("body", "recoverable"), [(SPEC_PLAN, True), (SOUNDNESS_PLAN, False)]
)
def test_each_sign_off_marker_makes_a_plan_of_record(
    body: str, recoverable: bool, ctx: SnapshotContext
) -> None:
    """Both markers mean cw's plan; only the first lets IMPL recover it."""
    entry = _entry(make_comment(body=body), ctx=ctx)
    assert entry["plan_of_record"] is True
    assert entry["holds"] is False
    assert not {"operator_grant", "approval_token"} & set(entry["grants"])
    assert ("approved_plan" in entry["grants"]) is recoverable


def test_github_text_from_anyone_holds_and_grants_but_does_not_approve() -> None:
    entry = _entry(make_comment(author_id="stranger"), ctx=GITHUB)
    assert entry["holds"] is True
    assert entry["grants"] == ["operator_grant", "voided_and_settle"]


# --- grants ---


@BOTH
def test_an_operator_comment_grants(ctx: SnapshotContext) -> None:
    assert _entry(make_comment(), ctx=ctx)["grants"] == TEXT_GRANTS


@BOTH
def test_a_claimed_send_back_holds_without_granting(ctx: SnapshotContext) -> None:
    entry = _entry(make_comment("c"), ctx=ctx, claimed=["c"])
    assert entry["holds"] is True
    assert not {"operator_grant", "approval_token"} & set(entry["grants"])
    assert _reason(entry, Purpose.OPERATOR_GRANT) == "claimed"


def test_a_held_send_back_is_named_on_github_only() -> None:
    held = _entry(make_comment(), ctx=GITHUB, hold=True)
    assert held["holds"] is True
    assert _reason(held, Purpose.OPERATOR_GRANT) == "claim_held"
    assert _entry(make_comment(), ctx=OTHER, hold=True)["grants"] == TEXT_GRANTS


@pytest.mark.parametrize(
    ("ctx", "comment", "reason"),
    [
        (OTHER, make_comment("c", author_id="stranger"), "author_not_operator"),
        (OTHER, make_comment("c", author_conflict=True), "author_conflict"),
        (OTHER, make_comment("c", agent_authored=True), "agent_authored"),
        (GITHUB, make_comment("c", agent_authored=True), "agent_authored"),
    ],
)
def test_a_claim_reason_never_hides_an_earlier_one(
    ctx: SnapshotContext, comment: SnapshotComment, reason: str
) -> None:
    entry = _entry(comment, ctx=ctx, claimed=["c"], hold=True)
    assert _reason(entry, Purpose.OPERATOR_GRANT) == reason


@BOTH
@pytest.mark.parametrize("tail", [" -->", ": " + "a" * 64 + " -->"])
def test_the_approval_audit_comment_grants_nothing_as_an_operator(
    tail: str, ctx: SnapshotContext
) -> None:
    plain = _entry(make_comment(body="approved"), ctx=ctx)
    audit = _entry(make_comment(body=PLAN_APPROVED_AUDIT_PREFIX + tail), ctx=ctx)
    assert audit["grants"] == ["voided_and_settle"]
    assert audit["holds"] is True
    assert audit["bindings"] == plain["bindings"]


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


def test_an_unresolved_login_is_named_for_the_approved_plan() -> None:
    entry = _entry(make_comment(body=SPEC_PLAN), ctx=GITHUB, gh_login=None)
    assert _reason(entry, Purpose.APPROVED_PLAN) == "login_unresolved"
    assert "approved_plan" not in entry["grants"]


# --- the pre-flight resolutions comment and body (RFC 0028 C1a, #4653) ---

RESOLUTIONS = f"R1: do X\n{RESOLUTIONS_MARKER}"
UNSET = SnapshotContext(operator_ids=(OPERATOR,), holds_claims=True)


@BOTH
def test_a_resolutions_comment_gets_the_new_grant(ctx: SnapshotContext) -> None:
    entry = _entry(make_comment(body=RESOLUTIONS), ctx=ctx)
    assert entry["grants"] == [*TEXT_GRANTS, "preflight_resolutions"]
    assert "preflight_resolutions" not in _entry(make_comment(), ctx=ctx)["grants"]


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
        gh_login=None,
    )
    assert report["body_resolutions_reason"] == reason
    assert report["body_resolutions_bind"] is (reason == "bound")
