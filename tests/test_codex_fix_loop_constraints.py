"""Tests for cw.codex_fix_loop.constraints — binding operator constraints (#2633)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from cw.auto_dev_result import OperatorConstraintsSource
from cw.codex_fix_loop._driver import (
    _load_comment_constraints,
    _loop_inputs,
    _record_cycle0_snapshot,
)
from cw.codex_fix_loop.constraints import (
    SECTION_HEADING,
    SECTION_MAX_CHARS,
    constraint_breach,
    constraint_rules,
    constraints_from_comment,
    extract_forbidden,
    find_violations,
    merge_comment_constraints,
    render_section,
    select_constraint_comment,
    with_row_constraints,
)
from cw.codex_review import CODEX_FIX_CONSTRAINT_VIOLATION
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models.operator_constraint import (
    OperatorConstraint,
    render_constraint_entries,
    render_decided_entries,
)
from cw.stage_verification.baseline import cycle_touched_paths
from cw.stage_verification.fence import LEFT_STAGED_HINT, SETTLE_FINDING_HINT
from cw.stage_verification.growth import AdditionKind
from cw.stage_verification.posted_text import WITHHELD
from cw.ticket_snapshot import Purpose, SnapshotContext, bound_comments
from tests._codex_review_helpers import (
    _head_baseline,
    _observed_comments,
    _write,
    snapshot_of,
)
from tests._shared.git_repos import git_in
from tests._shared.review_builders import _make_constraint
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.ticket_context import make_comment, make_snapshot_from

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.codex_fix_loop.constraints import ConstraintViolation, OperatorConstraints
    from cw.models import TicketTask
    from cw.stage_verification.fence import FenceBreach
    from cw.ticket_snapshot import SnapshotComment, TicketSnapshot

_LOGIN = "operator-login"
_RESOLUTIONS_HEADER = "## Pre-flight Resolutions (operator)"
_ROUND_2_PREFIX = "Round-2 plan approved"
_SCAN_HEADER = "## Pending Verification Scan"
_ITEM_8 = (
    "Do not attach up to 4,000 characters of hook output to `blocker.details`: "
    "a secret-scanning hook (gitleaks, detect-secrets, trufflehog) could echo a "
    "matched secret into a public ticket comment."
)
_ITEM_10 = (
    "No ADR edits, no `# noqa`, no `# type: ignore`, no new per-file-ignore, "
    "no new lock, no subprocess under `sessions_lock`."
)
_RESOLUTION_2321 = (
    "No new persisted `TicketTask` field: reuse `blocked_on_pr`, `blocked_reason`, "
    "the new disposition constant and the widened `WatchedPr.source`."
)


def _body(comment: dict[str, object]) -> str:
    body = comment["body"]
    assert isinstance(body, str)
    return body


def _resolutions() -> dict[str, object]:
    return next(
        c for c in _observed_comments() if _body(c).startswith(_RESOLUTIONS_HEADER)
    )


def _select(
    comments: list[dict[str, object]], *, ticket_text: str | None = None
) -> dict[str, object] | None:
    """The constraint comment the evaluator and the selector pick from *comments*."""
    rows = bound_comments(
        snapshot_of(comments),
        SnapshotContext(github=True),
        Purpose.CONSTRAINTS,
        claimed_ids=frozenset(),
        claim_hold=False,
    )
    return select_constraint_comment(rows, ticket_text=ticket_text)


class TestObservedFixture:
    def test_fixture_keeps_the_observed_key_set(self) -> None:
        keys = {
            "author",
            "authorAssociation",
            "body",
            "createdAt",
            "id",
            "includesCreatedEdit",
            "isMinimized",
            "minimizedReason",
            "reactionGroups",
            "url",
            "viewerDidAuthor",
        }
        comments = _observed_comments()

        assert len(comments) == 4
        assert all(set(c) == keys for c in comments)
        assert all(c["author"] == {"login": _LOGIN} for c in comments)


class TestSelectConstraintComment:
    def test_marker_comment_by_operator_selected(self) -> None:
        selected = _select(_observed_comments())

        assert selected is not None
        assert _body(selected).startswith(_RESOLUTIONS_HEADER)

    def test_unmarked_operator_comment_ignored(self) -> None:
        comments = [
            c for c in _observed_comments() if _body(c).startswith(_ROUND_2_PREFIX)
        ]

        assert len(comments) == 1
        assert _select(comments) is None

    def test_agent_authored_comment_quoting_the_marker_is_ignored(self) -> None:
        scans = [c for c in _observed_comments() if _body(c).startswith(_SCAN_HEADER)]
        # Hand-built boundary case: the same capture without its fixed header,
        # so only the agent-authored marker can exclude it.
        headerless = copy.deepcopy(scans[0])
        headerless["body"] = _body(scans[0]).removeprefix(_SCAN_HEADER)

        assert len(scans) == 2
        assert RESOLUTIONS_MARKER in _body(scans[0])
        assert "auto-dev-preflight-resolutions" in _body(scans[1])
        assert _select(scans) is None
        assert _select([headerless]) is None

    def test_resolutions_comment_that_self_discloses_is_not_a_constraint(
        self,
    ) -> None:
        """#2617: a resolutions-marker comment that says it was relayed on behalf
        of the operator loses constraint authority (fail closed)."""
        disclosed = copy.deepcopy(_resolutions())
        disclosed["body"] = (
            f"{_body(_resolutions())}\n\nRelayed on behalf of the operator."
        )
        assert _select([disclosed]) is None

    def test_resolutions_comment_without_disclosure_is_still_selected(self) -> None:
        """#2617 control: the undisclosed resolutions comment is still selected."""
        assert _select([copy.deepcopy(_resolutions())]) is not None

    def test_untrusted_author_ignored(self) -> None:
        outsider = {**_resolutions(), "authorAssociation": "NONE"}
        assert _select([outsider]) is None

    @pytest.mark.parametrize(
        "header", ["## Multi-Marker Gate Blocked", "## Blocking Review Findings"]
    )
    def test_fixed_header_comment_ignored(self, header: str) -> None:
        """Hand-built boundary case: a marker-bearing pipeline fixed header."""
        comment: dict[str, object] = {
            "author": {"login": _LOGIN},
            "body": f"{header}\n\nDo not add `foo_bar`.\n{RESOLUTIONS_MARKER}",
            "createdAt": "2026-10-08T00:00:00Z",
        }

        assert _select([comment]) is None

    def test_newest_marker_comment_wins(self) -> None:
        later = copy.deepcopy(_resolutions())
        later["createdAt"] = "2026-10-09T00:00:00Z"
        later["id"] = "IC_kwDOPLACEHOLDER000000099"

        selected = _select([*_observed_comments(), later])

        assert selected is not None
        assert selected["id"] == "IC_kwDOPLACEHOLDER000000099"

    def test_body_marker_in_ticket_text_defers_to_ticket_context(self) -> None:
        ticket = f"Ticket body.\n{RESOLUTIONS_MARKER}"

        assert _select(_observed_comments(), ticket_text=ticket) is None

    def test_no_comments_select_nothing(self) -> None:
        assert select_constraint_comment([], ticket_text=None) is None

    def test_sparse_comments_do_not_raise(self) -> None:
        """Hand-built boundary cases the capture cannot show."""
        undated = constraints_from_comment({"body": "Do not add `foo_bar`."})
        assert (undated.created_at, undated.author) == (None, "")
        assert [(r.dated, r.author) for r in undated.rules] == [(None, None)]
        assert constraints_from_comment({"body": None}).body == ""


class TestExtractForbidden:
    @pytest.mark.parametrize(
        "text",
        [
            "Do not add `foo_bar`.",
            "don't introduce `foo_bar`.",
            "don\N{RIGHT SINGLE QUOTATION MARK}t introduce `foo_bar`.",
            "do not create `foo_bar`.",
            "Do not re-add `foo_bar`.",
            "do not build `foo_bar`.",
            "must not add `foo_bar`.",
            "Never create `foo_bar`.",
            "no new `foo_bar` module.",
            "DO NOT ADD `foo_bar`.",
        ],
    )
    def test_each_pinned_phrase_matches(self, text: str) -> None:
        assert extract_forbidden(text) == (frozenset({"foo_bar"}), frozenset())

    @pytest.mark.parametrize(
        "text",
        [
            "must not build `foo_bar`.",
            "remove `foo_bar`.",
            "drop `foo_bar`.",
            "without `foo_bar`.",
            "delete `foo_bar`.",
            "do not remove `foo_bar`.",
        ],
    )
    def test_phrases_outside_the_pinned_set_do_not_match(self, text: str) -> None:
        assert extract_forbidden(text) == (frozenset(), frozenset())

    @pytest.mark.parametrize(
        "text", ["redo not add `foo_bar`.", "casino new `foo_bar`."]
    )
    def test_word_bounded(self, text: str) -> None:
        assert extract_forbidden(text) == (frozenset(), frozenset())

    @pytest.mark.parametrize(
        "text",
        [
            "Do not add this. Use `foo_bar` instead.",
            "Do not add this\n`foo_bar` instead.",
        ],
    )
    def test_sentence_scoped(self, text: str) -> None:
        assert extract_forbidden(text) == (frozenset(), frozenset())

    @pytest.mark.parametrize(
        ("span", "expected"),
        [
            ("`foo_bar()`", {"foo_bar"}),
            ("` foo_bar.`", {"foo_bar"}),  # a "." + space would end the sentence
            ("`src/cw/x.py`", {"src/cw/x.py"}),
            ("`blocker.details`", {"blocker.details"}),
            ("`# noqa`", set()),
            ("`a b`", set()),
            ("`ab`", set()),
        ],
    )
    def test_backtick_strip_and_shape_rules(
        self, span: str, expected: set[str]
    ) -> None:
        tokens, _kinds = extract_forbidden(f"Do not add {span} here.")

        assert tokens == expected

    def test_lock_keyword_yields_lock_kind(self) -> None:
        assert extract_forbidden("no new lock.")[1] == {AdditionKind.LOCK}
        assert extract_forbidden("no new `sessions_lock` user.")[1] == frozenset()

    @pytest.mark.parametrize("text", ["do not add a state file.", "no new sidecar."])
    def test_state_phrases_yield_state_kind(self, text: str) -> None:
        assert extract_forbidden(text)[1] == {AdditionKind.STATE_FILE}

    def test_worked_example_resolution_8_yields_nothing(self) -> None:
        """`attach` is not a pinned verb, so `blocker.details` is never forbidden."""
        assert extract_forbidden(_ITEM_8) == (frozenset(), frozenset())

    def test_worked_example_resolution_10_yields_sessions_lock_and_lock_kind(
        self,
    ) -> None:
        assert extract_forbidden(_ITEM_10) == (
            frozenset({"sessions_lock"}),
            frozenset({AdditionKind.LOCK}),
        )

    def test_whole_observed_resolutions_comment(self) -> None:
        """The Deferred sentence's `;` after "A7" cuts before `TicketTask` (#3204)."""
        body = _body(_resolutions())

        assert _ITEM_8 in body
        assert extract_forbidden(body) == (
            frozenset({"sessions_lock"}),
            frozenset({AdditionKind.LOCK}),
        )

    def test_semicolon_joined_approved_paths_are_not_forbidden(self) -> None:
        """Ticket reproduction 1: the `;` ends the region before approved paths."""
        assert extract_forbidden(
            "Do not add new helpers; the approved edit to `src/pkg/a.py` and "
            "`src/pkg/b.py` stays."
        ) == (frozenset(), frozenset())

    def test_two_sentence_form_still_yields_nothing(self) -> None:
        """Ticket reproduction 2: the two-sentence form yields nothing."""
        assert extract_forbidden(
            "Do not add new helpers. The approved edit to `src/pkg/a.py` stays."
        ) == (frozenset(), frozenset())

    def test_worked_example_2321_reuse_list_is_not_forbidden(self) -> None:
        """`TicketTask` is the documented residual (Design 5); reuse list is clear."""
        tokens = extract_forbidden(_RESOLUTION_2321)[0]

        assert tokens == frozenset({"TicketTask"})
        assert not {"blocked_on_pr", "blocked_reason", "WatchedPr.source"} & tokens

    def test_colon_after_named_span_drops_list_without_reuse_word(self) -> None:
        assert extract_forbidden(
            "No new persisted `TicketTask` field: `blocked_on_pr`, `blocked_reason`."
        )[0] == frozenset({"TicketTask"})

    @pytest.mark.parametrize(
        "text",
        [
            "Do not add `foo_bar`, reuse `baz_qux`.",
            "Do not add `foo_bar`, keep `baz_qux`.",
            "Do not add `foo_bar`, keeping `baz_qux`.",
            "Do not add `foo_bar`, reusing `baz_qux`.",
            "Do not add `foo_bar`, use `baz_qux` instead.",
            "Do not add `foo_bar`, using `baz_qux`.",
            "Do not add `foo_bar`; the approved `baz_qux` stays.",
        ],
    )
    def test_allow_word_ends_the_region(self, text: str) -> None:
        assert extract_forbidden(text)[0] == frozenset({"foo_bar"})

    def test_allow_word_after_the_span_does_not_cut(self) -> None:
        """Documented residual (Design 5): trailing allow phrase fails closed."""
        assert extract_forbidden("Do not add `foo_bar` but `baz_qux` is allowed.")[
            0
        ] == frozenset({"foo_bar", "baz_qux"})

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("no new use of `foo_bar`.", {"foo_bar"}),
            ("Do not add `a_one` for unapproved `baz_qux`.", {"a_one", "baz_qux"}),
        ],
    )
    def test_non_allow_lookalikes_keep_spans_forbidden(
        self, text: str, expected: set[str]
    ) -> None:
        assert extract_forbidden(text)[0] == frozenset(expected)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "Do not add the following: `foo_bar`, `baz_qux`.",
                {"foo_bar", "baz_qux"},
            ),
            ("Never create: `src/cw/x.py`.", {"src/cw/x.py"}),
        ],
    )
    def test_bare_colon_after_the_verb_does_not_end_the_region(
        self, text: str, expected: set[str]
    ) -> None:
        assert extract_forbidden(text)[0] == frozenset(expected)

    def test_colon_after_a_named_span_ends_the_region(self) -> None:
        assert extract_forbidden("Do not add `foo_bar`: `baz_qux` is fine.")[
            0
        ] == frozenset({"foo_bar"})

    def test_spans_before_the_prohibition_verb_are_not_forbidden(self) -> None:
        assert extract_forbidden("In `src/cw/x.py` do not add `foo_bar`.")[
            0
        ] == frozenset({"foo_bar"})

    def test_each_prohibition_in_a_sentence_gets_its_own_region(self) -> None:
        assert extract_forbidden("Do not add `foo_bar`; never create `baz_qux`.")[
            0
        ] == frozenset({"foo_bar", "baz_qux"})

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Do not add `a;b` or `foo_bar`.", {"foo_bar"}),
            ("Do not add `keep` and `foo_bar`.", {"keep", "foo_bar"}),
            ("Do not add `no new` or `foo_bar`.", {"foo_bar"}),
        ],
    )
    def test_separator_and_allow_word_inside_a_backticked_span_do_not_cut(
        self, text: str, expected: set[str]
    ) -> None:
        assert extract_forbidden(text)[0] == frozenset(expected)

    def test_kinds_stay_whole_sentence(self) -> None:
        """Deliberate (Design 4): kinds scan the whole sentence, not the region."""
        assert extract_forbidden("Do not add helpers; keep the existing lock.") == (
            frozenset(),
            frozenset({AdditionKind.LOCK}),
        )

    def test_constraint_rule_keeps_whole_sentence_text(self) -> None:
        (rule,) = constraint_rules(
            "Do not add `foo_bar`; the approved edit to `src/pkg/a.py` stays.",
            from_row=True,
        )

        assert rule.sentence == (
            "Do not add `foo_bar`; the approved edit to `src/pkg/a.py` stays."
        )
        assert rule.tokens == frozenset({"foo_bar"})
        assert rule.from_row is True


def _constraints(text: str, created_at: str | None = None) -> OperatorConstraints:
    comment: dict[str, object] = {
        "author": {"login": _LOGIN},
        "body": f"{text}\n{RESOLUTIONS_MARKER}",
        "id": "IC_kwDOPLACEHOLDER000000042",
    }
    if created_at is not None:
        comment["createdAt"] = created_at
    return constraints_from_comment(comment)


class TestPromptSection:
    def test_heading_and_marker_line_stripped(self) -> None:
        constraints = constraints_from_comment(_resolutions())

        section = render_section(constraints)

        assert section is not None
        assert section.startswith(SECTION_HEADING)
        assert _RESOLUTIONS_HEADER in section
        assert RESOLUTIONS_MARKER not in section
        assert constraints.created_at == "2026-10-07T22:06:12Z"

    def test_size_cap_with_truncation_note(self) -> None:
        section = render_section(_constraints("x" * (SECTION_MAX_CHARS + 500)))

        assert section is not None
        assert "x" * (SECTION_MAX_CHARS + 1) not in section
        assert "[truncated" in section

    def test_none_without_constraints(self) -> None:
        assert render_section(None) is None


def _repo(make_git_repo: Callable[..., Path], base: str = "a = 1\n") -> Path:
    repo = make_git_repo("constraints")
    _write(repo / "src" / "a.py", base)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-m", "base")
    return repo


def _violations(
    repo: Path, constraints: OperatorConstraints
) -> list[ConstraintViolation]:
    baseline = _head_baseline(repo)
    cycle_touched_paths(repo, baseline)  # stages the cycle, as the loop does
    return find_violations(repo, baseline, constraints)


def _breach(repo: Path, constraints: OperatorConstraints) -> FenceBreach | None:
    baseline = _head_baseline(repo)
    cycle_touched_paths(repo, baseline)
    return constraint_breach(repo, baseline, constraints, cycle=3)


_FOO = _constraints("Do not add `foo_bar`.")


class TestFindViolations:
    def test_new_definition_of_forbidden_token_is_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\ndef foo_bar():\n    pass\n")

        found = _violations(repo, _FOO)

        assert [(v.path, v.line, v.label) for v in found] == [
            ("src/a.py", 2, "foo_bar")
        ]

    def test_forbidden_token_new_to_the_file_is_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "from x import foo_bar\na = foo_bar()\n")

        found = _violations(repo, _FOO)

        assert [v.line for v in found] == [1, 2]

    def test_token_in_a_file_the_cycle_creates_is_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "b.py", "def foo_bar():\n    pass\n")

        found = _violations(repo, _FOO)

        assert [(v.path, v.line) for v in found] == [("src/b.py", 1)]

    def test_new_file_whose_path_matches_the_token_is_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "outbox.py", "x = 1\n")

        found = _violations(repo, _constraints("no new `outbox.py` module."))

        assert [(v.path, v.line, v.label) for v in found] == [
            ("src/outbox.py", None, "outbox.py")
        ]

    def test_token_the_file_already_contained_never_parks_an_edit(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo, "def foo_bar():\n    return 1\n")
        _write(repo / "src" / "a.py", "def foo_bar():\n    return foo_bar or 2\n")

        assert _violations(repo, _FOO) == []

    def test_word_boundary(self, make_git_repo: Callable[..., Path]) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "mode_filename = 1\nxmode_file = 2\n")

        assert _violations(repo, _constraints("Do not add `mode_file`.")) == []

    def test_renamed_lock_caught_by_kind(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\n_guard = threading.Lock()\n")

        found = _violations(repo, _constraints("no new lock."))

        assert [(v.line, v.label) for v in found] == [(2, AdditionKind.LOCK.value)]

    def test_existing_lock_line_edited_is_not_a_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo, "_L = threading.Lock()\n")
        _write(repo / "src" / "a.py", "_L = threading.Lock()  # guards a\n")

        assert _violations(repo, _constraints("no new lock.")) == []

    def test_test_files_ignored(self, make_git_repo: Callable[..., Path]) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "tests" / "test_a.py", "def foo_bar():\n    pass\n")
        _write(repo / "tests" / "foo_bar", "x\n")

        assert _violations(repo, _FOO) == []

    def test_docs_only_mention_of_a_forbidden_token_never_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "README.md", "We removed `foo_bar` on purpose.\n")
        _write(repo / "docs" / "notes.yaml", "foo_bar: gone\n")
        _write(repo / "docs" / "foo_bar", "x\n")
        _write(repo / "pkg" / "docs" / "foo_bar.rst", "foo_bar\n")

        assert _violations(repo, _FOO) == []

    def test_source_mention_still_parks_next_to_a_docs_mention(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "README.md", "foo_bar is gone\n")
        _write(repo / "src" / "a.py", "a = 1\ndef foo_bar():\n    pass\n")

        found = _violations(repo, _FOO)

        assert [(v.path, v.line) for v in found] == [("src/a.py", 2)]

    def test_removed_line_is_not_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo, "a = 1\nfoo_bar = 2\n")
        _write(repo / "src" / "a.py", "a = 1\n")

        assert _violations(repo, _FOO) == []


class TestConstraintBreach:
    def test_breach_cites_constraint_label_and_file_line(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\ndef foo_bar():\n    pass\n")
        constraints = _constraints("Do not add `foo_bar`.", "2026-10-07T22:06:12Z")

        breach = _breach(repo, constraints)

        assert breach is not None
        assert (
            "Constraint (from the auto-dev-preflight-resolutions comment by "
            "operator-login, dated 2026-10-07T22:06:12Z): "
            '"Do not add `foo_bar`."'
        ) in breach.details
        assert "- src/a.py:2 adds foo_bar: def foo_bar():" in breach.details
        assert breach.paths == ("src/a.py",)

    def test_new_file_line_and_undated_constraint(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "outbox.py", "x = 1\n")

        breach = _breach(repo, _constraints("no new `outbox.py` module."))

        assert breach is not None
        assert "- src/outbox.py (new file) adds outbox.py" in breach.details
        assert "comment by operator-login): " in breach.details

    def test_an_unknown_author_is_named_as_unknown(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\n")

        breach = _breach(
            repo, constraints_from_comment({"body": "Do not add `foo_bar`."})
        )

        assert breach is not None
        assert "comment by an unknown author): " in breach.details

    def test_added_line_goes_through_describe_added_line(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        long_line = "foo_bar = compute()  # " + "z" * 300
        _write(
            repo / "src" / "a.py",
            f'a = 1\nfoo_bar_password = "hunter2"; foo_bar = 1\n{long_line}\n',
        )

        breach = _breach(repo, _FOO)

        assert breach is not None
        assert f"- src/a.py:2 adds foo_bar: {WITHHELD}" in breach.details
        assert "hunter2" not in breach.details
        assert "z" * 121 not in breach.details

    def test_breach_hint_has_leftstaged_and_guard_switch(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\n")

        breach = _breach(repo, _FOO)

        assert breach is not None
        assert breach.recovery_hint is not None
        assert LEFT_STAGED_HINT in breach.recovery_hint
        assert SETTLE_FINDING_HINT in breach.recovery_hint
        assert "codex_fix_loop_growth_guard_enabled" in breach.recovery_hint

    def test_reason_is_constraint_violation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\n")

        breach = _breach(repo, _FOO)

        assert breach is not None
        assert breach.reason == CODEX_FIX_CONSTRAINT_VIOLATION

    def test_clean_cycle_returns_none(self, make_git_repo: Callable[..., Path]) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 2\n")

        assert _breach(repo, _FOO) is None


# --- #2964: constraints recorded on the cw row with `cw review constrain` ---

_ROW_INTRO = (
    "The operator's constraints recorded on this ticket's cw row with "
    "`cw review constrain` are binding. Do not introduce anything they rule "
    "out, even when a finding suggests it:\n\n"
)
_COMMENT_INTRO = (
    "The pre-flight resolutions comment on this ticket is binding. Do not "
    "introduce anything it rules out, even when a finding suggests it:\n\n"
)
_ROW_LABEL = 'Constraint (recorded on the cw row with `cw review constrain`): "'


def _entry(text: str, round_: int = 1) -> OperatorConstraint:
    return OperatorConstraint(
        text=text,
        recorded_at=datetime(2026, 11, 5, 10, 0, tzinfo=UTC),
        actor="octocat",
        round=round_,
    )


def _row_only(*texts: str) -> OperatorConstraints:
    merged = with_row_constraints(
        None, [_entry(text, n) for n, text in enumerate(texts, start=1)]
    )
    assert merged is not None
    return merged


class TestWithRowConstraints:
    def test_no_entries_returns_the_comment_unchanged(self) -> None:
        assert with_row_constraints(_FOO, []) is _FOO
        assert with_row_constraints(None, []) is None

    def test_row_only_values(self) -> None:
        merged = _row_only("Do not add `foo_bar`.")
        assert merged.body == ""
        assert merged.author == ""
        assert merged.created_at is None
        assert merged.comment_id is None
        assert merged.forbidden_tokens == frozenset({"foo_bar"})
        assert all(rule.from_row for rule in merged.rules)
        assert merged.row_body == render_constraint_entries(
            [_entry("Do not add `foo_bar`.")]
        )

    def test_both_concatenate_rules_and_keep_comment_fields(self) -> None:
        comment = _constraints("Do not add `foo_bar`.", "2026-10-07T22:06:12Z")
        merged = with_row_constraints(comment, [_entry("Never add a lock.")])
        assert merged is not None
        assert merged.body == comment.body
        assert merged.author == comment.author == _LOGIN
        assert merged.created_at == "2026-10-07T22:06:12Z"
        assert merged.comment_id == comment.comment_id
        assert merged.rules[: len(comment.rules)] == comment.rules
        assert [rule.from_row for rule in merged.rules] == [False, True]
        assert merged.forbidden_tokens == frozenset({"foo_bar"})
        assert merged.forbidden_kinds == frozenset({AdditionKind.LOCK})

    def test_comment_rules_are_not_flagged_from_row(self) -> None:
        assert not any(rule.from_row for rule in _FOO.rules)
        assert all(rule.from_row for rule in constraint_rules(_ITEM_10, from_row=True))


class TestRowPromptSection:
    def test_comment_only_is_byte_identical(self) -> None:
        section = render_section(_constraints("Do not add `foo_bar`."))
        assert section == (f"{SECTION_HEADING}\n{_COMMENT_INTRO}Do not add `foo_bar`.")

    def test_row_only_has_no_comment_intro(self) -> None:
        merged = _row_only("Do not add `foo_bar`.")
        section = render_section(merged)
        assert section == f"{SECTION_HEADING}\n{_ROW_INTRO}{merged.row_body}"
        assert "resolutions comment" not in section

    def test_both_render_comment_then_row_block(self) -> None:
        merged = with_row_constraints(
            _constraints("No new `outbox.py` module."), [_entry("Never add a lock.")]
        )
        section = render_section(merged)
        assert section == (
            f"{SECTION_HEADING}\n{_COMMENT_INTRO}No new `outbox.py` module.\n\n"
            f"{_ROW_INTRO}{render_constraint_entries([_entry('Never add a lock.')])}"
        )

    def test_row_text_is_never_truncated(self) -> None:
        text = "Do not add `foo_bar`. " + "y" * (SECTION_MAX_CHARS + 500)
        section = render_section(_row_only(text))
        assert section is not None
        assert text in section
        assert "[truncated" not in section


class TestRowConstraintBreach:
    def test_row_label_and_row_hint(self, make_git_repo: Callable[..., Path]) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\n")

        breach = _breach(repo, _row_only("Do not add `foo_bar`."))

        assert breach is not None
        assert breach.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert f'{_ROW_LABEL}Do not add `foo_bar`."' in breach.details
        assert "auto-dev-preflight-resolutions" not in breach.details
        assert "dated" not in breach.details
        assert breach.recovery_hint is not None
        assert breach.recovery_hint.startswith(
            "A constraint the operator recorded with `cw review constrain` rules"
            " this out. It is append-only and cannot be superseded yet (#2968);"
        )
        assert SETTLE_FINDING_HINT in breach.recovery_hint
        assert "codex_fix_loop_growth_guard_enabled" in breach.recovery_hint
        assert LEFT_STAGED_HINT in breach.recovery_hint

    def test_mixed_breach_labels_each_rule_by_origin(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\nbaz_qux = 2\n")
        merged = with_row_constraints(
            _constraints("Do not add `foo_bar`.", "2026-10-07T22:06:12Z"),
            [_entry("Do not add `baz_qux`.")],
        )
        assert merged is not None

        breach = _breach(repo, merged)

        assert breach is not None
        assert (
            "Constraint (from the auto-dev-preflight-resolutions comment by "
            "operator-login, dated 2026-10-07T22:06:12Z): "
            '"Do not add `foo_bar`."'
        ) in breach.details
        assert f'{_ROW_LABEL}Do not add `baz_qux`."' in breach.details
        assert breach.recovery_hint is not None
        assert "#2968" in breach.recovery_hint

    def test_comment_only_breach_keeps_the_comment_hint(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nfoo_bar = 1\n")

        breach = _breach(repo, _FOO)

        assert breach is not None
        assert breach.recovery_hint is not None
        assert breach.recovery_hint.startswith(
            "The resolutions comment rules this out."
        )
        assert "#2968" not in breach.recovery_hint


# --- #2984: plan-derived entries are prompt text only -----------------------

_DECIDED_INTRO = (
    "The approved plan recorded these choices on purpose. Do not build code that"
    " reverses or works around them, even when a finding asks you to; leave such"
    " a finding alone:\n\n"
)
_PLAN_NON_GOAL = "Do not add `auth_guard`; the plan keeps auth out of scope."


class TestDecidedBody:
    def test_plan_entry_sets_decided_body_and_renders_a_third_block(self) -> None:
        plan = _make_constraint(_PLAN_NON_GOAL, kind="non_goal")
        merged = with_row_constraints(None, [plan])
        assert merged is not None
        assert merged.decided_body == render_decided_entries([plan])
        assert merged.row_body == ""
        assert render_section(merged) == (
            f"{SECTION_HEADING}\n{_DECIDED_INTRO}{merged.decided_body}"
        )

    def test_plan_non_goal_creates_no_guard_rule(self) -> None:
        merged = with_row_constraints(
            None, [_make_constraint(_PLAN_NON_GOAL, kind="non_goal")]
        )
        assert merged is not None
        assert merged.rules == ()
        assert merged.forbidden_tokens == frozenset()
        assert merged.forbidden_kinds == frozenset()

    def test_same_text_as_an_operator_entry_still_yields_the_rule(self) -> None:
        merged = with_row_constraints(None, [_make_constraint(_PLAN_NON_GOAL)])
        assert merged is not None
        assert merged.forbidden_tokens == frozenset({"auth_guard"})
        assert merged.decided_body == ""

    def test_operator_output_is_byte_identical_beside_plan_entries(self) -> None:
        operator = [_entry("Do not add `foo_bar`."), _entry("Never add a lock.", 3)]
        plan = _make_constraint(_PLAN_NON_GOAL, kind="non_goal", round_=2)
        comment = _constraints("No new `outbox.py` module.")
        today = with_row_constraints(comment, operator)
        merged = with_row_constraints(comment, [operator[0], plan, operator[1]])
        assert today is not None
        assert merged is not None
        assert merged.rules == today.rules
        assert merged.row_body == today.row_body
        today_section = render_section(today)
        assert today_section is not None
        assert render_section(merged) == (
            f"{today_section}\n\n{_DECIDED_INTRO}{merged.decided_body}"
        )

    def test_plan_entry_never_breaches(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _repo(make_git_repo)
        _write(repo / "src" / "a.py", "a = 1\nauth_guard = 1\n")
        merged = with_row_constraints(
            None, [_make_constraint(_PLAN_NON_GOAL, kind="non_goal")]
        )
        assert merged is not None
        assert _breach(repo, merged) is None
        assert _breach(repo, _row_only(_PLAN_NON_GOAL)) is not None


# --- one author rule, two picks (RFC 0028 C1a, #4653) ------------------------

_GITHUB = SnapshotContext(github=True, holds_claims=True)
_MCP = SnapshotContext(holds_claims=False)
_UNSET = SnapshotContext(operator_ids=("op",), holds_claims=True)
_ON_BOTH = pytest.mark.parametrize("ctx", [_GITHUB, _MCP], ids=["github", "declared"])


def _marked(comment_id: str, text: str, **kwargs: Any) -> SnapshotComment:
    return make_comment(comment_id, body=f"{text}\n{RESOLUTIONS_MARKER}", **kwargs)


def _claiming(*comment_ids: str) -> TicketTask:
    return _make_ticket_task(
        posted_comments=[
            {"comment_id": value, "session_id": "s-0", "stage": "impl"}
            for value in comment_ids
        ]
    )


def _loaded(
    comments: list[SnapshotComment],
    ctx: SnapshotContext,
    *claimed: str,
    ticket_text: str | None = None,
    **snapshot: Any,
) -> OperatorConstraints | None:
    return _load_comment_constraints(
        make_snapshot_from(comments, **snapshot), ctx, _claiming(*claimed), ticket_text
    )


_OLDER = _marked(
    "IC_1", "Do not add `older.py`.", author_id="op", created_at="2026-11-01T00:00:00Z"
)
_NEWER = _marked(
    "IC_2",
    "Do not add `newer.py`.",
    author_id="colleague",
    created_at="2026-11-02T00:00:00Z",
)


@_ON_BOTH
def test_a_newer_qualifying_comment_replaces_an_older_one(ctx: SnapshotContext) -> None:
    found = _loaded([_OLDER, _NEWER], ctx)

    assert found is not None
    assert (found.comment_id, found.author) == ("IC_2", "colleague")
    assert found.forbidden_tokens == {"newer.py"}
    # Both picks are that one comment: it renders once.
    assert found.extra_bodies == ()
    section = render_section(found)
    assert section is not None
    assert section.count("Do not add `newer.py`.") == 1


@_ON_BOTH
@pytest.mark.parametrize(
    "extra_claims",
    [(), ("https://github.com/o/r/issues/1#issuecomment-9",)],
    ids=["claimed", "held"],
)
def test_a_claimed_newest_constrains_beside_the_newest_unclaimed(
    ctx: SnapshotContext, extra_claims: tuple[str, ...]
) -> None:
    """A claim never removes a prohibition, nor does a hold drop the older one."""
    found = _loaded([_OLDER, _NEWER], ctx, "IC_2", *extra_claims)

    assert found is not None
    assert found.comment_id == "IC_2"
    assert found.forbidden_tokens == {"newer.py", "older.py"}
    assert found.extra_bodies == (_OLDER.body,)
    assert [(r.dated, r.author) for r in found.rules] == [
        ("2026-11-02T00:00:00Z", "colleague"),
        ("2026-11-01T00:00:00Z", "op"),
    ]


def test_a_claimed_comment_with_no_prohibition_does_not_drop_the_older_ones() -> None:
    found = _loaded([_OLDER, _marked("IC_2", "Proceed.")], _GITHUB, "IC_2")

    assert found is not None
    assert found.forbidden_tokens == {"older.py"}


@pytest.mark.parametrize("ctx", [_GITHUB, _MCP], ids=["github", "mcp"])
def test_a_reported_marker_comment_adds_a_prohibition_and_grants_nothing(
    ctx: SnapshotContext,
) -> None:
    """The one thing a session's own unmarked marker comment can do (#4654)."""
    reported = _marked("IC_9", "Do not add `foo_bar`.")
    assert not reported.agent_authored

    found = _loaded([reported], ctx, "IC_9")

    assert found is not None
    assert found.forbidden_tokens == {"foo_bar"}
    granted = bound_comments(
        make_snapshot_from([reported]),
        ctx,
        Purpose.PREFLIGHT_RESOLUTIONS,
        claimed_ids={"IC_9"},
        claim_hold=False,
    )
    assert list(granted) == []


def test_a_claimed_only_comment_still_constrains() -> None:
    found = _loaded([_OLDER], _GITHUB, "IC_1")

    assert found is not None
    assert found.forbidden_tokens == {"older.py"}
    assert found.extra_bodies == ()


def test_each_comment_is_its_own_block_with_its_own_cap() -> None:
    long = _marked("IC_2", "Do not add `newer.py`. " + "x" * (SECTION_MAX_CHARS + 9))
    older = _marked("IC_1", "Do not add `older.py`. " + "y" * (SECTION_MAX_CHARS + 9))
    section = render_section(_loaded([older, long], _GITHUB, "IC_2"))

    assert section is not None
    assert section.count(_COMMENT_INTRO) == 2
    assert section.count("[truncated") == 2
    assert section.index("`newer.py`") < section.index("`older.py`")
    assert RESOLUTIONS_MARKER not in section


def test_each_breach_line_names_its_own_comment(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo)
    _write(repo / "src" / "older.py", "x = 1\n")
    _write(repo / "src" / "newer.py", "x = 1\n")
    found = _loaded([_OLDER, _NEWER], _GITHUB, "IC_2")
    assert found is not None

    breach = _breach(repo, found)

    assert breach is not None
    assert "comment by op, dated 2026-11-01T00:00:00Z): " in breach.details
    assert "comment by colleague, dated 2026-11-02T00:00:00Z): " in breach.details


def test_merge_keeps_one_rule_per_sentence_and_drops_missing_picks() -> None:
    def _pick(comment_id: str) -> dict[str, object]:
        return {
            "id": comment_id,
            "author": {"login": comment_id},
            "body": "Never add a lock.",
        }

    assert merge_comment_constraints([None, None]) is None
    merged = merge_comment_constraints([None, _pick("a"), _pick("b"), _pick("a")])
    assert merged is not None
    assert (merged.comment_id, merged.author) == ("a", "a")
    assert merged.extra_bodies == ("Never add a lock.",)
    assert [rule.author for rule in merged.rules] == ["a"]


@pytest.mark.parametrize(
    ("association", "suppressed"), [("OWNER", True), ("NONE", False), (None, False)]
)
def test_only_a_binding_body_replaces_the_comment(
    association: str | None, suppressed: bool
) -> None:
    text = f"Ticket.\n{RESOLUTIONS_MARKER}"
    found = _loaded(
        [_OLDER, _NEWER],
        _GITHUB,
        "IC_2",
        ticket_text=text,
        body=text,
        author_association=association,
    )
    assert (found is None) is suppressed


def test_an_unset_tracker_binds_no_comment_and_a_row_entry_still_constrains(
    make_git_repo: Callable[..., Path],
) -> None:
    comment = _marked(
        "IC_1", "Do not add `foo_bar`.", author_id="op", author_association=None
    )
    text = f"Ticket.\n{RESOLUTIONS_MARKER}"
    assert _loaded([comment], _UNSET, body=text, author_association=None) is None
    # Nor does the body of an unset tracker suppress anything.
    trusted = _marked("IC_2", "Do not add `foo_bar`.")
    assert _loaded(
        [trusted], _UNSET, ticket_text=text, body=text, author_association=None
    )

    repo = _repo(make_git_repo)
    branch = git_in(repo, "rev-parse", "--abbrev-ref", "HEAD")
    snapshot = make_snapshot_from([comment])
    bare = _make_ticket_task()
    inputs = _loop_inputs(repo, bare, branch, _UNSET, snapshot)
    assert inputs.constraints is None
    assert inputs.constraints_source is OperatorConstraintsSource.TRACKER_UNREADABLE
    ruled = _make_ticket_task(operator_constraints=[_entry("Do not add `foo_bar`.")])
    inputs = _loop_inputs(repo, ruled, branch, _UNSET, snapshot)
    assert inputs.constraints is not None
    assert inputs.constraints.forbidden_tokens == {"foo_bar"}


def test_a_stored_github_snapshot_without_associations_binds_nothing() -> None:
    old = [c.model_copy(update={"author_association": None}) for c in (_OLDER, _NEWER)]
    assert _loaded(old, _GITHUB) is None


def test_the_latest_cycle0_read_is_kept() -> None:
    """#4603: a session round reads again after its turn; the loop binds that."""
    first, second = snapshot_of([]), make_snapshot_from([make_comment()])
    reads = iter([first, second])
    seen: list[TicketSnapshot | None] = []
    ctx = _record_cycle0_snapshot(
        SnapshotContext(resolve=lambda _task, _stage: next(reads)), seen
    )

    for _ in range(2):
        ctx.resolve(_make_ticket_task(), "review")

    assert seen == [second]
