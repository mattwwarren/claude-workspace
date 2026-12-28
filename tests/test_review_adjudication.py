"""Tests for the Claude-native adjudication seam (GitHub #1805).

1:1 with the ``src/cw/review_adjudication/`` package per the CLAUDE.md Testing
convention (the module became a package in #2011; this file covers its whole
public surface, and ``tests/test_review_adjudication_reexports.py`` guards the
re-export list that keeps it importable from one place). Reuses
``tests/conftest.py``'s ``_make_finding``/``_make_diff`` fixtures rather than
re-declaring equivalents.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from cw.auto_dev_result import Review
from cw.events import read_events
from cw.models.enums import OrchestratorEventType
from cw.review_adjudication import (
    REJECTED_ENTRY_SEVERITY,
    VOIDED_RATIONALE_PREFIX,
    Adjudication,
    VoidedFinding,
    _fix_is_substantiated,
    apply_adjudication,
    apply_voided_suppression,
    find_voided_matches,
    matched_adjudications,
    merge_deferred_adjudications,
    parse_deferred_findings_md,
    parse_voided_findings_block,
    render_deferred_findings_md,
    render_voided_findings_block,
    verify_fixed_dispositions,
)
from cw.review_findings import AcceptedFinding, CapturedDiff, Finding, ReviewVerdict
from tests._shared.review_builders import _make_diff, _make_finding, _make_gap_finding

_LOGGER = "cw.review_adjudication"
_TICKET = "T-1814"
_FIX_RESCUE_LOG = "rescued fixed disposition via fix-substantiation content rescue"


def _diff_with_removed_line(
    file: str,
    removed_text: str,
    context_text: str = "unrelated context line",
    **overrides: object,
) -> CapturedDiff:
    """CapturedDiff with genuine ``-``/context-intact raw hunk text (#2007).

    ``_make_diff`` cannot produce this — its ``file_diffs`` bodies are always
    ``+``-only (see its own docstring), so it can never exercise the
    removed-line predicate the fix-substantiation rescue is built on. Only
    ``file_diffs`` carries realistic content here: ``file_line_text`` /
    ``file_window_text`` stay empty because that rescue reads ``file_diffs``
    exclusively, and leaving them empty proves it.
    """
    raw = (
        f"+++ b/{file}\n@@ -1,3 +1,2 @@\n {context_text}\n"
        f"-{removed_text}\n more context\n"
    )
    kwargs: dict[str, object] = {
        "text": raw,
        "files": {file: []},
        "file_diffs": {file: raw},
        "file_line_text": {file: {}},
        "file_window_text": {file: {}},
    }
    kwargs.update(overrides)
    return CapturedDiff.model_validate(kwargs)


def _diff_with_deleted_file(file: str, *removed_lines: str) -> CapturedDiff:
    """CapturedDiff for a fix that deletes *file* outright (#2420).

    Mirrors what ``_parse_unified_diff`` (``cw.codex_review._diff``)
    actually produces for a ``+++ /dev/null`` block: the deleted path
    never enters ``files``, ``file_diffs``, ``file_line_text``, or
    ``file_window_text`` — only ``text``, the untouched raw diff, still
    carries the ``deleted file mode``/``+++ /dev/null`` markers.
    """
    body = "\n".join(f"-{line}" for line in (removed_lines or ("old content",)))
    text = (
        f"diff --git a/{file} b/{file}\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        f"--- a/{file}\n"
        "+++ /dev/null\n"
        f"@@ -1,{len(removed_lines) or 1} +0,0 @@\n"
        f"{body}\n"
    )
    return CapturedDiff(text=text)


def _accepted(finding: Finding, **overrides: object) -> AcceptedFinding:
    """An AcceptedFinding at its post-consolidate default disposition."""
    kwargs: dict[str, object] = {"finding": finding, "reviewers": ["Test Reviewer"]}
    kwargs.update(overrides)
    return AcceptedFinding.model_validate(kwargs)


def _verdict(*accepted: AcceptedFinding, **overrides: object) -> ReviewVerdict:
    """A ReviewVerdict shaped exactly the way ``consolidate_verdict`` builds one.

    ``blocking``/``must_fix``/``review`` are derived from *accepted* with every
    disposition still at its ``"fixed"`` default — the genuine cycle-0 baseline
    ``apply_adjudication`` must preserve (R3).
    """
    must_fix = [af.finding for af in accepted if af.finding.severity == "MUST_FIX"]
    review = Review(
        must_fix_initial=len(must_fix),
        should_fix=sum(1 for af in accepted if af.finding.severity == "SHOULD_FIX"),
        fix_cycles_used=0,
        deferred=0,
        agents_run=len(accepted) or 1,
    )
    kwargs: dict[str, object] = {
        "blocking": bool(must_fix),
        "must_fix": must_fix,
        "reviewed_sha": "abc1234",
        "accepted": list(accepted),
        "review": review,
    }
    kwargs.update(overrides)
    return ReviewVerdict.model_validate(kwargs)


def _adjudication(finding: Finding, **overrides: object) -> Adjudication:
    """An Adjudication keyed to *finding* (defaults to ``outcome="fix"``)."""
    kwargs: dict[str, object] = {
        "severity": finding.severity,
        "file": finding.file,
        "line_start": finding.line_start,
        "line_end": finding.line_end,
        "evidence": finding.evidence,
        "summary": finding.summary,
        "outcome": "fix",
    }
    kwargs.update(overrides)
    return Adjudication.model_validate(kwargs)


def _make_voided_finding(**overrides: object) -> VoidedFinding:
    """Minimal-but-valid :class:`VoidedFinding` with keyword overrides (#1814).

    Defaults line up with ``conftest._finding_kwargs`` so
    ``_make_voided_finding()`` matches ``_make_finding()`` under
    :func:`find_voided_matches` with no argument juggling at the call site.

    Deliberately defined here rather than in ``tests/conftest.py``: unlike
    ``_make_finding``/``_make_reviewer_doc``/``_make_diff``, ``VoidedFinding``
    is one ticket's machinery, not a source type every test file needs. The
    consumer test files import it from this module, the same cross-file helper
    idiom ``tests/_codex_review_helpers.py`` already establishes.
    """
    kwargs: dict[str, object] = {
        "severity": "MUST_FIX",
        "file": "src/cw/foo.py",
        "summary": "Bug here",
        "evidence": "def broken():",
        "operator_comment_id": "mattwwarren@2026-08-11T02:43:30Z",
        "operator_comment_excerpt": "this is intentional, do not re-raise it",
        "voided_at": "2026-08-11T02:43:30Z",
        "original_rationale": "deliberate design choice, documented in the ADR",
    }
    kwargs.update(overrides)
    return VoidedFinding.model_validate(kwargs)


_NO_ENTRY_DETAIL = "no adjudication entry recorded for this finding"


class TestApplyAdjudicationDispositions:
    def test_explicit_fix_survives_convergence_default(self) -> None:
        from cw.review_convergence import decided_finding

        finding = _make_finding(severity="SHOULD_FIX")
        verdict = _verdict(_accepted(finding))
        (item,) = apply_adjudication(verdict, [_adjudication(finding)]).accepted
        assert item.adjudicated_fix
        assert decided_finding(item, "optional").disposition == "fixed"
        assert AcceptedFinding.model_validate_json(item.model_dump_json()) == item

    def test_legacy_verdict_defaults_to_optional_deferral(self) -> None:
        from cw.review_convergence import decided_finding

        finding = _make_finding(severity="SHOULD_FIX")
        legacy = _accepted(finding).model_dump(mode="json")
        legacy.pop("adjudicated_fix", None)
        item = AcceptedFinding.model_validate(legacy)

        assert not item.adjudicated_fix
        assert decided_finding(item, "optional in-scope improvement").disposition == (
            "deferred"
        )

    def test_deferred_adjudication_never_serializes_as_fixed(self) -> None:
        """#1805 Round-2 fixture: a DEFERred finding must not read 'fixed'."""
        finding = _make_finding(severity="SHOULD_FIX")
        verdict = _verdict(_accepted(finding))
        adj = _adjudication(
            finding,
            outcome="defer",
            rationale="out of scope, handle in follow-up sweep",
        )

        result = apply_adjudication(verdict, [adj])

        assert result.accepted[0].disposition != "fixed"
        assert result.accepted[0].disposition == "deferred"
        assert (
            result.accepted[0].disposition_detail
            == "out of scope, handle in follow-up sweep"
        )

    def test_no_action_adjudication_never_serializes_as_fixed(self) -> None:
        """#1805 Round-1 fixture: a never-actioned PRINCIPLE finding."""
        finding = _make_finding(severity="PRINCIPLE")
        verdict = _verdict(_accepted(finding))

        result = apply_adjudication(verdict, [])

        assert result.accepted[0].disposition != "fixed"
        assert result.accepted[0].disposition == "dropped"
        assert result.accepted[0].disposition_detail == _NO_ENTRY_DETAIL

    def test_rejected_adjudication_stamps_rejected(self) -> None:
        finding = _make_finding(severity="SHOULD_FIX")
        verdict = _verdict(_accepted(finding))
        adj = _adjudication(
            finding, outcome="reject", rationale="deliberate tradeoff, documented"
        )

        result = apply_adjudication(verdict, [adj])

        assert result.accepted[0].disposition == "rejected"
        assert (
            result.accepted[0].disposition_detail == "deliberate tradeoff, documented"
        )

    def test_fix_adjudication_stamps_fixed(self) -> None:
        finding = _make_finding(severity="MUST_FIX")
        verdict = _verdict(_accepted(finding))

        result = apply_adjudication(verdict, [_adjudication(finding)])

        assert result.accepted[0].disposition == "fixed"

    def test_non_fix_outcome_requires_rationale(self) -> None:
        finding = _make_finding()
        with pytest.raises(ValidationError):
            _adjudication(finding, outcome="defer", rationale="   ")


class TestApplyAdjudicationUnmatchedEntries:
    def test_unmatched_adjudication_entry_does_not_raise_and_is_counted(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R4: an orphaned entry degrades + is counted, never raises."""
        finding = _make_finding(severity="SHOULD_FIX", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding))
        # line_end off by one -> matches no accepted finding's location key.
        stale = _adjudication(
            finding, line_end=11, outcome="reject", rationale="stale anchor"
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            result = apply_adjudication(verdict, [stale])

        assert result.unmatched_adjudication_count == 1
        assert result.accepted[0].disposition == "dropped"
        assert result.accepted[0].disposition_detail == _NO_ENTRY_DETAIL
        assert any(
            "adjudication entry did not match" in rec.getMessage()
            and finding.file in rec.getMessage()
            for rec in caplog.records
        )

    def test_duplicate_entries_for_one_finding_first_wins_and_second_counted(
        self,
    ) -> None:
        finding = _make_finding(severity="SHOULD_FIX")
        verdict = _verdict(_accepted(finding))
        first = _adjudication(finding, outcome="reject", rationale="first wins")
        second = _adjudication(finding, outcome="defer", rationale="shadowed")

        result = apply_adjudication(verdict, [first, second])

        assert result.accepted[0].disposition == "rejected"
        assert result.accepted[0].disposition_detail == "first wins"
        assert result.unmatched_adjudication_count == 1


class TestApplyAdjudicationRecomputesVerdict:
    def test_must_fix_rejected_recomputes_blocking_false(self) -> None:
        """R3: stale pre-adjudication blocking/must_fix must be recomputed."""
        finding = _make_finding(severity="MUST_FIX")
        verdict = _verdict(_accepted(finding))
        assert verdict.blocking is True
        assert verdict.must_fix == [finding]

        result = apply_adjudication(
            verdict,
            [_adjudication(finding, outcome="reject", rationale="reviewer is wrong")],
        )

        assert result.blocking is False
        assert result.must_fix == []

    def test_must_fix_deferred_recomputes_blocking_false(self) -> None:
        finding = _make_finding(severity="MUST_FIX")
        verdict = _verdict(_accepted(finding))

        result = apply_adjudication(
            verdict,
            [_adjudication(finding, outcome="defer", rationale="out of scope")],
        )

        assert result.blocking is False
        assert result.must_fix == []

    def test_must_fix_dropped_keeps_blocking_true(self) -> None:
        """R3/R4 fail-safe: an undecided MUST_FIX must never stop blocking."""
        finding = _make_finding(severity="MUST_FIX")
        verdict = _verdict(_accepted(finding))

        result = apply_adjudication(verdict, [])

        assert result.accepted[0].disposition == "dropped"
        assert result.blocking is True
        assert result.must_fix == [finding]

    def test_review_deferred_recomputed(self) -> None:
        finding = _make_finding(severity="MUST_FIX")
        verdict = _verdict(_accepted(finding))
        assert verdict.review.deferred == 0

        result = apply_adjudication(
            verdict,
            [_adjudication(finding, outcome="defer", rationale="out of scope")],
        )

        assert result.review.deferred == 1

    def test_review_baseline_fields_preserved_verbatim(self) -> None:
        """R3: the cycle-0 baseline is preserved, never recomputed."""
        must_fix_finding = _make_finding(severity="MUST_FIX")
        should_fix_finding = _make_finding(
            severity="SHOULD_FIX", line_start=20, line_end=20, evidence="slow = True"
        )
        rejected_finding = _make_finding(
            severity="SHOULD_FIX", line_start=30, line_end=30, evidence="x = 1"
        )
        untouched_finding = _make_finding(
            severity="NIT", line_start=40, line_end=40, evidence="y = 2"
        )
        baseline = Review(
            must_fix_initial=7,
            should_fix=5,
            fix_cycles_used=3,
            deferred=0,
            agents_run=4,
            had_real_commit="committed",
        )
        verdict = _verdict(
            _accepted(must_fix_finding),
            _accepted(should_fix_finding),
            _accepted(rejected_finding),
            _accepted(untouched_finding),
            review=baseline,
        )

        result = apply_adjudication(
            verdict,
            [
                _adjudication(must_fix_finding, outcome="fix"),
                _adjudication(
                    should_fix_finding, outcome="defer", rationale="scale-demand item"
                ),
                _adjudication(
                    rejected_finding, outcome="reject", rationale="deliberate choice"
                ),
            ],
        )

        assert result.review.must_fix_initial == 7
        assert result.review.should_fix == 5
        assert result.review.fix_cycles_used == 3
        assert result.review.agents_run == 4
        assert result.review.had_real_commit == "committed"
        # Only `deferred` may change.
        assert result.review.deferred == 1


class TestApplyAdjudicationCollisionMatching:
    """R8: the collision that needs handling is 2+ findings, 1 entry."""

    @staticmethod
    def _colliding_pair() -> tuple[Finding, Finding]:
        one = _make_finding(
            severity="MUST_FIX",
            line_start=10,
            line_end=10,
            evidence="def broken():",
            summary="First finding here",
        )
        two = _make_finding(
            severity="MUST_FIX",
            line_start=10,
            line_end=10,
            evidence="    pass",
            summary="Second finding here",
        )
        return one, two

    def test_colliding_findings_share_one_entry_and_fall_back_to_unmatched(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        one, two = self._colliding_pair()
        verdict = _verdict(_accepted(one), _accepted(two))
        entry = _adjudication(
            one,
            evidence="something neither finding quoted",
            outcome="reject",
            rationale="ambiguous anchor",
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            result = apply_adjudication(verdict, [entry])

        assert [af.disposition for af in result.accepted] == ["dropped", "dropped"]
        assert all(af.disposition_detail == _NO_ENTRY_DETAIL for af in result.accepted)
        assert result.unmatched_adjudication_count == 1
        assert any(
            "adjudication entry did not match" in rec.getMessage()
            for rec in caplog.records
        )

    def test_one_entry_resolved_by_evidence_tiebreak_among_colliding_findings(
        self,
    ) -> None:
        one, two = self._colliding_pair()
        verdict = _verdict(_accepted(one), _accepted(two))
        entry = _adjudication(two, outcome="defer", rationale="out of scope for now")

        result = apply_adjudication(verdict, [entry])

        assert result.accepted[0].disposition == "dropped"
        assert result.accepted[0].disposition_detail == _NO_ENTRY_DETAIL
        assert result.accepted[1].disposition == "deferred"
        assert result.accepted[1].disposition_detail == "out of scope for now"
        assert result.unmatched_adjudication_count == 0


class TestVerifyFixedDispositions:
    def test_verify_fixed_dispositions_downgrades_untouched_fixed_finding(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _make_finding(file="src/cw/other.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _make_diff(files={"src/cw/foo.py": [10]})

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "dropped"
        assert "src/cw/other.py" in result.accepted[0].disposition_detail
        assert any(
            "downgraded 'fixed' disposition" in rec.getMessage()
            for rec in caplog.records
        )

    def test_verify_fixed_dispositions_retains_touched_fixed_finding(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _make_diff(files={"src/cw/foo.py": [10]})

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "fixed"
        assert result.accepted[0].disposition_detail == ""
        assert caplog.records == []

    def test_verify_fixed_dispositions_retains_touched_file_level_finding(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=None, line_end=None)
        verdict = _verdict(_accepted(finding, disposition="fixed"))

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert result.accepted[0].disposition == "fixed"

    def test_verify_fixed_dispositions_downgrades_untouched_file_level_finding(
        self,
    ) -> None:
        finding = _make_finding(file="src/cw/other.py", line_start=None, line_end=None)
        verdict = _verdict(_accepted(finding, disposition="fixed"))

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert result.accepted[0].disposition == "dropped"

    @pytest.mark.parametrize("disposition", ["deferred", "rejected", "dropped"])
    def test_verify_fixed_dispositions_ignores_non_fixed_dispositions(
        self, disposition: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _make_finding(file="src/cw/other.py", line_start=10, line_end=10)
        verdict = _verdict(
            _accepted(finding, disposition=disposition, disposition_detail="kept")
        )
        fix_diff = _make_diff(files={"src/cw/foo.py": [10]})

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == disposition
        assert result.accepted[0].disposition_detail == "kept"
        assert caplog.records == []

    def test_downgrade_increments_downgraded_disposition_count(self) -> None:
        # #2000: before this counter, a verify-fixes downgrade left no
        # structured trace at all -- the record silently said "dropped" and
        # nothing said how many claims had been walked back.
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/other.py", line_start=10, line_end=10),
                disposition="fixed",
            ),
            _accepted(
                _make_finding(file="src/cw/also_other.py", line_start=10, line_end=10),
                disposition="fixed",
            ),
        )
        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )
        assert result.downgraded_disposition_count == 2
        assert verdict.downgraded_disposition_count == 0

    def test_no_downgrade_leaves_downgraded_disposition_count_zero(self) -> None:
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/foo.py", line_start=10, line_end=10),
                disposition="fixed",
            )
        )
        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )
        assert result.downgraded_disposition_count == 0
        # #2009: a confirmed zero on the sentinel block, not "not reported".
        assert result.review.downgraded_disposition_count == 0

    def test_downgrade_count_is_mirrored_onto_the_sentinel_review_block(
        self,
    ) -> None:
        # #2009: the embedded sentinel `Review` carries the same count as the
        # top-level field, so the artifact cannot disagree with itself.
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/other.py", line_start=10, line_end=10),
                disposition="fixed",
            )
        )
        assert verdict.review.downgraded_disposition_count is None

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert result.review.downgraded_disposition_count == 1
        assert result.review.downgraded_disposition_count == (
            result.downgraded_disposition_count
        )
        # The rest of the frozen block is untouched.
        assert result.review.must_fix_initial == verdict.review.must_fix_initial
        assert result.review.rejected_count == verdict.review.rejected_count

    def test_downgraded_count_is_fresh_not_accumulated(self) -> None:
        # #2000: computed from THIS call's own downgrades only. Stage 3 calls
        # verify_fixed_dispositions exactly once, so accumulating a prior
        # value would double-count a re-run rather than describe this pass.
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/foo.py", line_start=10, line_end=10),
                disposition="fixed",
            ),
            downgraded_disposition_count=7,
        )
        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )
        assert result.downgraded_disposition_count == 0

    def test_downgrade_log_carries_reviewer_severity_and_title(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # #2000: the pre-existing WARNING named only file/line -- not enough to
        # identify WHICH finding's "fixed" claim was walked back.
        finding = _make_finding(
            severity="SHOULD_FIX",
            file="src/cw/other.py",
            line_start=10,
            line_end=10,
            summary="claimed fixed but untouched",
        )
        verdict = _verdict(
            _accepted(
                finding,
                reviewers=["Code Quality Reviewer"],
                disposition="fixed",
            )
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            verify_fixed_dispositions(
                verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
            )

        assert any(
            "downgraded 'fixed' disposition" in rec.getMessage()
            and "Code Quality Reviewer" in rec.getMessage()
            and "SHOULD_FIX" in rec.getMessage()
            and "claimed fixed but untouched" in rec.getMessage()
            and "src/cw/other.py" in rec.getMessage()
            for rec in caplog.records
        )

    @pytest.mark.parametrize("disposition", ["deferred", "rejected", "dropped"])
    def test_non_fixed_disposition_never_increments_counter(
        self, disposition: str
    ) -> None:
        # #2000: sibling of test_verify_fixed_dispositions_ignores_non_fixed_
        # dispositions -- a pass-through must not be counted as a downgrade.
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/other.py", line_start=10, line_end=10),
                disposition=disposition,
            )
        )
        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )
        assert result.downgraded_disposition_count == 0

    def test_downgrade_of_a_must_fix_leaves_blocking_and_must_fix_stale(self) -> None:
        """Record-only (#1805 R1): a downgrade never re-opens the gate.

        Realistic pipeline shape: apply_adjudication stamps a MUST_FIX
        'fixed' (blocking becomes False), then verify_fixed_dispositions
        downgrades it to 'dropped' because the fix-cycle diff never touched
        it. blocking/must_fix are deliberately left as apply_adjudication set
        them -- verify_fixed_dispositions relabels the record, it does not
        recompute the gate. The caller (auto-dev-review.md Step 3c) is
        responsible for surfacing the downgrade via friction_highlights.
        """
        finding = _make_finding(
            severity="MUST_FIX", file="src/cw/other.py", line_start=10, line_end=10
        )
        adjudicated = apply_adjudication(
            _verdict(_accepted(finding)), [_adjudication(finding, outcome="fix")]
        )
        assert adjudicated.blocking is False
        assert adjudicated.must_fix == []

        result = verify_fixed_dispositions(
            adjudicated,
            _make_diff(files={"src/cw/unrelated.py": [1]}),
            ticket_id=_TICKET,
        )

        assert result.accepted[0].disposition == "dropped"
        assert result.blocking is False
        assert result.must_fix == []

    def test_downgrade_emits_one_event_per_downgrade(self) -> None:
        # #2009: the downgrade was visible only in a log line and a count on
        # the verdict artifact; the event is its durable audit record.
        finding = _make_finding(
            severity="SHOULD_FIX",
            file="src/cw/other.py",
            line_start=10,
            line_end=12,
            summary="claimed fixed but untouched",
        )
        verdict = _verdict(
            _accepted(finding, reviewers=["Code Quality Reviewer"], disposition="fixed")
        )

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        events = read_events(
            event_types=[OrchestratorEventType.REVIEW_FIXED_DISPOSITION_DOWNGRADED]
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["file"] == "src/cw/other.py"
        assert payload["line_start"] == 10
        assert payload["line_end"] == 12
        assert payload["severity"] == "SHOULD_FIX"
        assert payload["summary"] == "claimed fixed but untouched"
        assert payload["reviewers"] == ["Code Quality Reviewer"]
        assert payload["disposition_detail"] == (result.accepted[0].disposition_detail)

    def test_downgrade_event_correlates_to_ticket_id(self) -> None:
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/other.py", line_start=10, line_end=10),
                disposition="fixed",
            ),
            _accepted(
                _make_finding(file="src/cw/also_other.py", line_start=10, line_end=10),
                disposition="fixed",
            ),
        )

        verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        events = read_events(
            event_types=[OrchestratorEventType.REVIEW_FIXED_DISPOSITION_DOWNGRADED]
        )
        assert len(events) == 2
        assert {e.correlation_id for e in events} == {_TICKET}

    def test_no_downgrade_emits_no_event(self) -> None:
        verdict = _verdict(
            _accepted(
                _make_finding(file="src/cw/foo.py", line_start=10, line_end=10),
                disposition="fixed",
            )
        )

        verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert (
            read_events(
                event_types=[OrchestratorEventType.REVIEW_FIXED_DISPOSITION_DOWNGRADED]
            )
            == []
        )


class TestVerifyFixedDispositionsContentRescue:
    """#2007: a fix that landed beyond the line-anchor tolerance is no longer
    walked back to ``"dropped"`` when the fix-cycle diff genuinely REMOVED the
    finding's cited evidence.

    The rescue is additive and strictly narrower than "the evidence text is
    somewhere in the hunk": it binds to ``file_diffs`` and matches only a
    ``-``-prefixed line, because reporting a fix as substantiated when the
    cited code was never removed is the exact false accept the substantiation
    bar exists to prevent.
    """

    def test_rescues_hunk_shifted_fix_via_removed_line_evidence(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_removed_line("src/cw/foo.py", finding.evidence)

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "fixed"
        assert result.downgraded_disposition_count == 0

    def test_does_not_rescue_evidence_present_only_as_context(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_removed_line(
            "src/cw/foo.py",
            removed_text="unrelated removal",
            context_text=finding.evidence,
        )

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "dropped"
        assert result.downgraded_disposition_count == 1

    def test_leaves_genuinely_absent_evidence_dropped(self) -> None:
        finding = _make_finding(file="src/cw/other.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert result.accepted[0].disposition == "dropped"

    def test_fix_substantiation_rescue_logs_info_with_declared_line(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Distinct wording from the classify-path and persist-path rescue logs
        # in cw.review_findings, so a log scan can tell the three apart.
        finding = _make_finding(file="src/cw/foo.py", line_start=42, line_end=42)
        fix_diff = _diff_with_removed_line("src/cw/foo.py", finding.evidence)

        with caplog.at_level(logging.INFO, logger=_LOGGER):
            assert _fix_is_substantiated(finding, fix_diff) is True

        assert _FIX_RESCUE_LOG in caplog.text
        assert "file=src/cw/foo.py" in caplog.text
        assert "line=42" in caplog.text


class TestVerifyFixedDispositionsWholeFileDeletion:
    """#2420: a fix that deletes the cited file outright is substantiated for
    every line in it — ``_parse_unified_diff`` drops a deleted file's hunk body
    from every structured substrate (``files``/``file_diffs``/``file_line_text``/
    ``file_window_text``), so only the raw ``text`` still carries the
    ``deleted file mode``/``+++ /dev/null`` markers.
    """

    def test_retains_fixed_disposition_for_line_anchored_finding_when_fix_deletes_file(
        self,
    ) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_deleted_file("src/cw/foo.py", "old code here")

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "fixed"
        assert result.downgraded_disposition_count == 0

    def test_retains_fixed_disposition_for_file_level_finding_when_fix_deletes_file(
        self,
    ) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=None, line_end=None)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_deleted_file("src/cw/foo.py", "old code here")

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "fixed"

    def test_no_downgrade_event_emitted_when_fix_deletes_cited_file(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_deleted_file("src/cw/foo.py", "old code here")

        verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert (
            read_events(
                event_types=[OrchestratorEventType.REVIEW_FIXED_DISPOSITION_DOWNGRADED]
            )
            == []
        )

    def test_fix_is_substantiated_true_when_fix_diff_deletes_cited_file(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        fix_diff = _diff_with_deleted_file("src/cw/foo.py", "old code here")

        assert _fix_is_substantiated(finding, fix_diff) is True

    def test_still_downgrades_when_deletion_is_of_an_unrelated_file(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        fix_diff = _diff_with_deleted_file("src/cw/bar.py", "gone")

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "dropped"

    def test_does_not_treat_diff_as_deletion_from_another_files_marker(self) -> None:
        finding = _make_finding(file="src/cw/foo.py", line_start=10, line_end=10)
        verdict = _verdict(_accepted(finding, disposition="fixed"))
        unrelated_deletion = _diff_with_deleted_file("src/cw/bar.py", "gone")
        other_file_hunk = (
            "diff --git a/src/cw/foo.py b/src/cw/foo.py\n"
            "index 2222222..3333333 100644\n"
            "--- a/src/cw/foo.py\n"
            "+++ b/src/cw/foo.py\n"
            "@@ -97,3 +97,3 @@\n"
            " unrelated context\n"
            "-old line 99\n"
            "+new line 99\n"
        )
        fix_diff = CapturedDiff(text=unrelated_deletion.text + other_file_hunk)

        result = verify_fixed_dispositions(verdict, fix_diff, ticket_id=_TICKET)

        assert result.accepted[0].disposition == "dropped"


# Split across two source lines only to stay under the 88-column ruff limit;
# the rendered artifact is a single line (asserted byte-for-byte below).
_MD_PROVENANCE_COMMENT = (
    "<!-- written by Stage 3 (auto-dev-review.md), consumed by "
    "Stage 4 Step 4d (auto-dev-finalize.md) -->"
)

_RENDERED_BOTH = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

Rejected (intentional / documented tradeoff):
- src/cw/foo.py — "Bug here" — deliberate tradeoff, documented inline

<!-- DEFERRED-REVIEW-FINDINGS
- severity: SHOULD_FIX
  summary: "Slow loop"
  file: src/cw/bar.py
  rationale: "handle when scale demands"
DEFERRED-REVIEW-FINDINGS -->
"""


def _rejected_adj() -> Adjudication:
    return Adjudication(
        severity="MUST_FIX",
        file="src/cw/foo.py",
        line_start=10,
        line_end=10,
        summary="Bug here",
        outcome="reject",
        rationale="deliberate tradeoff, documented inline",
    )


def _deferred_adj() -> Adjudication:
    return Adjudication(
        severity="SHOULD_FIX",
        file="src/cw/bar.py",
        line_start=20,
        line_end=20,
        summary="Slow loop",
        outcome="defer",
        rationale="handle when scale demands",
    )


class TestRenderDeferredFindingsMd:
    def test_render_deferred_findings_md_matches_documented_shape(self) -> None:
        rendered = render_deferred_findings_md([_rejected_adj(), _deferred_adj()])
        assert rendered == _RENDERED_BOTH

    def test_stamped_entries_carry_round_and_date_context(self) -> None:
        """#1840: an entry the CLI stamped renders its round/date context."""
        rendered = render_deferred_findings_md(
            [_stamped(_rejected_adj()), _stamped(_deferred_adj())]
        )
        assert rendered == _RENDERED_STAMPED

    def test_stamped_and_legacy_entries_render_independently(self) -> None:
        """#1840: one entry's stamp never leaks onto an unstamped sibling."""
        rendered = render_deferred_findings_md(
            [_rejected_adj(), _stamped(_deferred_adj(), 4)]
        )
        assert (
            '- src/cw/foo.py — "Bug here" — deliberate tradeoff, documented inline'
            in rendered
        )
        assert "[round" not in rendered
        assert f"  round: 4\n  recorded_at: {_STAMP_DATE}" in rendered

    def test_rejected_section_omitted_when_no_rejections(self) -> None:
        rendered = render_deferred_findings_md([_deferred_adj()])
        assert "Rejected (intentional / documented tradeoff):" not in rendered
        assert "DEFERRED-REVIEW-FINDINGS" in rendered

    def test_deferred_block_omitted_when_no_deferrals(self) -> None:
        rendered = render_deferred_findings_md([_rejected_adj()])
        assert "DEFERRED-REVIEW-FINDINGS" not in rendered
        assert "Rejected (intentional / documented tradeoff):" in rendered

    def test_all_fixed_renders_nothing(self) -> None:
        adj = Adjudication(
            severity="MUST_FIX",
            file="src/cw/foo.py",
            line_start=10,
            line_end=10,
            summary="Bug here",
            outcome="fix",
        )
        assert render_deferred_findings_md([adj]) == ""
        assert render_deferred_findings_md([]) == ""

    def test_render_deferred_findings_md_reconciles_with_stamped_verdict(self) -> None:
        """AC2: the rendered markdown and the stamped verdict agree."""
        rejected_finding = _make_finding(
            severity="MUST_FIX",
            file="src/cw/foo.py",
            line_start=10,
            line_end=10,
            summary="Bug here",
        )
        deferred_finding = _make_finding(
            severity="SHOULD_FIX",
            file="src/cw/bar.py",
            line_start=20,
            line_end=20,
            summary="Slow loop",
            evidence="slow = True",
        )
        adjudications = [
            _adjudication(
                rejected_finding,
                outcome="reject",
                rationale="deliberate tradeoff, documented inline",
            ),
            _adjudication(
                deferred_finding,
                outcome="defer",
                rationale="handle when scale demands",
            ),
        ]
        verdict = _verdict(_accepted(rejected_finding), _accepted(deferred_finding))

        stamped = apply_adjudication(verdict, adjudications)
        rendered = render_deferred_findings_md(adjudications)

        expected_disposition = {"reject": "rejected", "defer": "deferred"}
        by_location = {
            (af.finding.file, af.finding.summary): af for af in stamped.accepted
        }
        for adj in adjudications:
            assert adj.rationale in rendered
            assert adj.file in rendered
            assert adj.summary in rendered
            matched = by_location[(adj.file, adj.summary)]
            assert matched.disposition == expected_disposition[adj.outcome]
            assert matched.disposition_detail == adj.rationale


def _no_diff_anchor_finding(**overrides: object) -> Finding:
    """A #1817 marker finding: no diff artifact, fixed ``"N/A"`` file literal."""
    kwargs: dict[str, object] = {
        "severity": "MUST_FIX",
        "no_diff_anchor": True,
        "file": "N/A",
        "line_start": None,
        "line_end": None,
        "summary": "AC3's follow-up ticket was never filed",
        "evidence": "AC3: a follow-up ticket must exist before this ships",
    }
    kwargs.update(overrides)
    return _make_finding(**kwargs)


_OPERATOR_RATIONALE = (
    "acceptance criterion 3 requires a follow-up ticket for the deferred "
    "migration; none exists — operator must file it (or link the one that "
    "discharges it) before this ticket can ship"
)


class TestOperatorActionOutcome:
    """#1817: the OPERATOR ACTIONABLE route for a non-diff-anchorable MUST_FIX."""

    def test_operator_action_outcome_requires_rationale(self) -> None:
        finding = _no_diff_anchor_finding()
        with pytest.raises(ValidationError):
            _adjudication(finding, outcome="operator_action", rationale="   ")
        # Non-blank passes — the same `outcome != "fix"` gate, no new code.
        entry = _adjudication(
            finding, outcome="operator_action", rationale=_OPERATOR_RATIONALE
        )
        assert entry.outcome == "operator_action"

    def test_operator_action_outcome_requires_must_fix_severity(self) -> None:
        """Decision C2: OPERATOR ACTIONABLE is MUST_FIX-scoped at the model.

        A SHOULD_FIX ``no_diff_anchor`` finding routes through ordinary DEFER;
        it can never legally serialize into an ``operator_action`` entry.
        """
        should_fix = _no_diff_anchor_finding(severity="SHOULD_FIX")
        with pytest.raises(ValidationError):
            _adjudication(
                should_fix, outcome="operator_action", rationale=_OPERATOR_RATIONALE
            )
        for severity in ("NIT", "PRINCIPLE"):
            with pytest.raises(ValidationError):
                _adjudication(
                    _no_diff_anchor_finding(severity=severity),
                    outcome="operator_action",
                    rationale=_OPERATOR_RATIONALE,
                )

    def test_operator_action_outcome_requires_na_file_and_no_line_anchor(
        self,
    ) -> None:
        """A coordinating-session typo on file/line must fail fast (#1817 review).

        Mirrors the ``Finding`` invariant for a ``no_diff_anchor`` finding: an
        ``operator_action`` entry is copied straight off a ``no_diff_anchor``
        finding, which is itself model-pinned to ``file="N/A"`` with no line
        anchor — a mismatched entry here would fail the location-key match
        against its ``Finding`` and silently fall back to ``"dropped"``.
        """
        finding = _no_diff_anchor_finding()
        with pytest.raises(ValidationError):
            _adjudication(
                finding,
                outcome="operator_action",
                rationale=_OPERATOR_RATIONALE,
                file="src/cw/review_findings.py",
            )
        with pytest.raises(ValidationError):
            _adjudication(
                finding,
                outcome="operator_action",
                rationale=_OPERATOR_RATIONALE,
                line_start=5,
            )
        with pytest.raises(ValidationError):
            _adjudication(
                finding,
                outcome="operator_action",
                rationale=_OPERATOR_RATIONALE,
                line_end=5,
            )
        # The correct shape still passes — the same one every other test here
        # already constructs via _no_diff_anchor_finding()'s defaults.
        entry = _adjudication(
            finding, outcome="operator_action", rationale=_OPERATOR_RATIONALE
        )
        assert entry.file == "N/A"
        assert entry.line_start is None
        assert entry.line_end is None

    def test_apply_adjudication_operator_action_does_not_block(self) -> None:
        finding = _no_diff_anchor_finding()
        verdict = _verdict(_accepted(finding))
        assert verdict.blocking is True

        result = apply_adjudication(
            verdict,
            [
                _adjudication(
                    finding, outcome="operator_action", rationale=_OPERATOR_RATIONALE
                )
            ],
        )

        assert result.accepted[0].disposition == "operator_actionable"
        assert result.accepted[0].disposition_detail == _OPERATOR_RATIONALE
        assert result.blocking is False
        assert result.must_fix == []
        assert result.unmatched_adjudication_count == 0

    def test_unadjudicated_no_diff_anchor_must_fix_still_blocks_as_dropped(
        self,
    ) -> None:
        """AC4: #1714's no-silent-drop guarantee composes with the new marker."""
        finding = _no_diff_anchor_finding()
        verdict = _verdict(_accepted(finding))

        result = apply_adjudication(verdict, [])

        assert result.accepted[0].disposition == "dropped"
        assert result.accepted[0].disposition_detail == _NO_ENTRY_DETAIL
        assert result.blocking is True
        assert result.must_fix == [finding]

    def test_apply_adjudication_composes_all_four_outcomes_in_one_pass(self) -> None:
        fixed = _make_finding(severity="MUST_FIX", line_start=10, line_end=10)
        rejected = _make_finding(
            severity="SHOULD_FIX",
            file="src/cw/bar.py",
            line_start=20,
            line_end=20,
            summary="Rejected one",
        )
        deferred = _make_finding(
            severity="SHOULD_FIX",
            file="src/cw/baz.py",
            line_start=30,
            line_end=30,
            summary="Deferred one",
        )
        operator = _no_diff_anchor_finding()
        dropped = _make_finding(
            severity="MUST_FIX",
            file="src/cw/qux.py",
            line_start=40,
            line_end=40,
            summary="Nobody decided this one",
        )
        verdict = _verdict(
            _accepted(fixed),
            _accepted(rejected),
            _accepted(deferred),
            _accepted(operator),
            _accepted(dropped),
        )
        stale = _adjudication(
            _make_finding(
                severity="MUST_FIX",
                file="src/cw/gone.py",
                line_start=99,
                line_end=99,
            ),
            outcome="reject",
            rationale="stale anchor, matches nothing",
        )

        result = apply_adjudication(
            verdict,
            [
                _adjudication(fixed),
                _adjudication(rejected, outcome="reject", rationale="deliberate"),
                _adjudication(deferred, outcome="defer", rationale="out of scope"),
                _adjudication(
                    operator,
                    outcome="operator_action",
                    rationale=_OPERATOR_RATIONALE,
                ),
                stale,
            ],
        )

        assert [af.disposition for af in result.accepted] == [
            "fixed",
            "rejected",
            "deferred",
            "operator_actionable",
            "dropped",
        ]
        assert result.unmatched_adjudication_count == 1
        # Only the genuinely undecided MUST_FIX still blocks.
        assert result.must_fix == [dropped]
        assert result.blocking is True

    def test_render_deferred_findings_md_ignores_operator_action_entries(self) -> None:
        """``operator_action`` posts to the ticket, never to the PR body."""
        entry = Adjudication(
            severity="MUST_FIX",
            file="N/A",
            summary="AC3's follow-up ticket was never filed",
            outcome="operator_action",
            rationale=_OPERATOR_RATIONALE,
        )
        assert render_deferred_findings_md([entry]) == ""

        rendered = render_deferred_findings_md([entry, _deferred_adj()])
        assert "DEFERRED-REVIEW-FINDINGS" in rendered
        assert "AC3's follow-up ticket was never filed" not in rendered


class TestCoexistsWithTerminalSnapshot:
    """#1763's ``is_terminal_snapshot`` must survive this seam untouched.

    Both tickets add fields to ``ReviewVerdict``; they are additive and
    independent (#1763 marks which persisted snapshot is authoritative, #1805
    records adjudication disposition). Neither function here has any business
    re-deciding a snapshot's terminality, so both must pass whatever value
    they were handed straight through. ``model_copy(update=...)`` gives that
    for free — these tests exist so a future refactor to a direct
    ``ReviewVerdict(...)`` constructor (which would silently take the
    ``True`` default) fails loudly instead of mislabelling a cycle snapshot.
    """

    @pytest.mark.parametrize("terminal", [True, False])
    def test_apply_adjudication_preserves_is_terminal_snapshot(
        self, terminal: bool
    ) -> None:
        finding = _make_finding(severity="SHOULD_FIX")
        verdict = _verdict(_accepted(finding), is_terminal_snapshot=terminal)
        assert verdict.is_terminal_snapshot is terminal

        result = apply_adjudication(
            verdict,
            [_adjudication(finding, outcome="defer", rationale="out of scope")],
        )

        assert result.is_terminal_snapshot is terminal
        # The #1805 field is stamped on the same object, not instead of it.
        assert result.accepted[0].disposition == "deferred"
        assert result.unmatched_adjudication_count == 0

    @pytest.mark.parametrize("terminal", [True, False])
    def test_verify_fixed_dispositions_preserves_is_terminal_snapshot(
        self, terminal: bool
    ) -> None:
        finding = _make_finding(file="src/cw/other.py", line_start=10, line_end=10)
        verdict = _verdict(
            _accepted(finding, disposition="fixed"), is_terminal_snapshot=terminal
        )

        result = verify_fixed_dispositions(
            verdict, _make_diff(files={"src/cw/foo.py": [10]}), ticket_id=_TICKET
        )

        assert result.is_terminal_snapshot is terminal
        assert result.accepted[0].disposition == "dropped"

    def test_consolidate_shaped_verdict_defaults_to_terminal_and_zero_unmatched(
        self,
    ) -> None:
        """The one direct ``ReviewVerdict(...)`` construction site's shape.

        ``consolidate_verdict`` passes neither field, so both take their
        defaults: ``is_terminal_snapshot=True`` (a freshly consolidated verdict
        IS its pass's outcome, per #1763's docstring) and
        ``unmatched_adjudication_count=0`` (nothing has been adjudicated yet).
        """
        verdict = _verdict(_accepted(_make_finding(severity="SHOULD_FIX")))

        assert verdict.is_terminal_snapshot is True
        assert verdict.unmatched_adjudication_count == 0


class TestVoidedFingerprintIsContentAnchored:
    """#1814: identity is (severity, file, summary, evidence) — never lines."""

    def test_same_location_different_content_is_not_suppressed(self) -> None:
        """Acceptance criterion (a): a genuinely NEW finding at a voided
        finding's file+line is never suppressed."""
        fresh = _make_finding(
            summary="A different bug entirely",
            evidence="def also_broken():",
            line_start=10,
            line_end=10,
        )
        # VoidedFinding carries no line anchor at all — that absence IS the
        # zero-false-positive guarantee, not an omission.
        assert find_voided_matches([_accepted(fresh)], [_make_voided_finding()]) == {}

    def test_same_content_different_file_is_not_suppressed(self) -> None:
        moved_file = _make_finding(file="src/cw/bar.py")

        assert (
            find_voided_matches([_accepted(moved_file)], [_make_voided_finding()]) == {}
        )

    def test_same_content_different_lines_is_suppressed(self) -> None:
        """Line drift (#1715-style code motion) must not break the anchor."""
        drifted = _make_finding(line_start=417, line_end=419)

        matches = find_voided_matches([_accepted(drifted)], [_make_voided_finding()])

        assert list(matches) == [0]

    def test_evidence_whitespace_is_normalized(self) -> None:
        matches = find_voided_matches(
            [_accepted(_make_finding())],
            [_make_voided_finding(evidence="  def  broken():  ")],
        )

        assert list(matches) == [0]

    def test_evidence_leading_marker_is_not_stripped(self) -> None:
        """A leading ``+``/``-`` in evidence is real content, not stripped.

        Evidence is arbitrary reviewed source text (Markdown, YAML, diffs of
        diffs), not exclusively diff-hunk lines — a leading ``-``/``+`` can be
        a genuine part of the code (a YAML list item, a negative literal), not
        a diff marker. Stripping it risked collapsing two different findings
        onto the same fingerprint, which is exactly the false positive this
        ticket's zero-tolerance decision forbids (#1814 MUST_FIX). Same
        principle ``test_summary_whitespace_is_normalized_but_markers_are_not_stripped``
        already applies to ``summary``, now applied identically to ``evidence``.
        """
        assert (
            find_voided_matches(
                [_accepted(_make_finding(evidence="+def broken():"))],
                [_make_voided_finding(evidence="def broken():")],
            )
            == {}
        )
        assert (
            find_voided_matches(
                [_accepted(_make_finding(evidence="-def broken():"))],
                [_make_voided_finding(evidence="def broken():")],
            )
            == {}
        )

    def test_summary_whitespace_is_normalized_but_markers_are_not_stripped(
        self,
    ) -> None:
        """Prose keeps its leading ``+``/``-``: only whitespace is collapsed."""
        assert list(
            find_voided_matches(
                [_accepted(_make_finding(summary="Bug  here"))],
                [_make_voided_finding(summary=" Bug here ")],
            )
        ) == [0]
        assert (
            find_voided_matches(
                [_accepted(_make_finding(summary="-Bug here"))],
                [_make_voided_finding(summary="Bug here")],
            )
            == {}
        )

    def test_different_severity_is_not_suppressed(self) -> None:
        should_fix = _make_finding(severity="SHOULD_FIX")

        assert (
            find_voided_matches([_accepted(should_fix)], [_make_voided_finding()]) == {}
        )


class TestApplyVoidedSuppression:
    """#1814: the shared suppression seam both backends consult."""

    def test_matched_must_fix_is_rejected_and_stops_blocking(self) -> None:
        voided_finding = _make_finding()
        live_finding = _make_finding(
            summary="A real, unadjudicated bug", evidence="def also_broken():"
        )
        verdict = _verdict(_accepted(voided_finding), _accepted(live_finding))

        suppressed, adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )

        assert suppressed.blocking is True
        assert suppressed.must_fix == [live_finding]
        assert suppressed.accepted[0].disposition == "rejected"
        assert "mattwwarren@2026-08-11T02:43:30Z" in (
            suppressed.accepted[0].disposition_detail
        )
        assert suppressed.accepted[1].disposition == "fixed"
        assert len(adjudications) == 1
        assert adjudications[0].outcome == "reject"
        assert adjudications[0].rationale.strip()
        assert adjudications[0].summary == voided_finding.summary

    def test_stamped_rationale_is_the_public_prefix_then_comment_id_and_space(
        self,
    ) -> None:
        """Pins the shape ``cw.review_history`` corroborates a void by."""
        comment_id = "mattwwarren@2026-08-11T02:43:30Z"
        verdict = _verdict(_accepted(_make_finding()))

        suppressed, adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )

        expected = f"{VOIDED_RATIONALE_PREFIX}{comment_id} "
        assert adjudications[0].rationale.startswith(expected)
        assert suppressed.accepted[0].disposition_detail.startswith(expected)

    def test_sole_must_fix_voided_clears_blocking(self) -> None:
        verdict = _verdict(_accepted(_make_finding()))

        suppressed, adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )

        assert suppressed.blocking is False
        assert suppressed.must_fix == []
        assert len(adjudications) == 1

    def test_no_matches_returns_verdict_unchanged(self) -> None:
        verdict = _verdict(_accepted(_make_finding()))

        suppressed, adjudications = apply_voided_suppression(
            verdict,
            [_make_voided_finding(file="src/cw/unrelated.py")],
            ticket_id=_TICKET,
        )

        assert adjudications == []
        assert suppressed == verdict
        assert suppressed.accepted[0].disposition == "fixed"

    def test_debt_finding_passes_through_untouched(self) -> None:
        """#1837 regression lock: DEBT severity is invisible to suppression.

        A DEBT finding is never in ``must_fix`` to begin with, and voided
        matching is severity-scoped, so the new severity must not perturb this
        seam in either direction.
        """
        debt = _make_finding(severity="DEBT")
        verdict = _verdict(_accepted(_make_finding()), _accepted(debt))

        suppressed, adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )

        assert len(adjudications) == 1
        assert suppressed.accepted[1].finding == debt
        assert suppressed.accepted[1].disposition == "fixed"
        assert debt not in suppressed.must_fix

    def test_empty_voided_list_returns_verdict_unchanged(self) -> None:
        verdict = _verdict(_accepted(_make_finding()))

        suppressed, adjudications = apply_voided_suppression(
            verdict, [], ticket_id=_TICKET
        )

        assert adjudications == []
        assert suppressed == verdict

    def test_frozen_baseline_fields_preserved_verbatim(self) -> None:
        """Mirrors ``apply_adjudication``'s own frozen-cycle-0 contract (R3)."""
        verdict = _verdict(
            _accepted(_make_finding()),
            _accepted(_make_finding(severity="SHOULD_FIX", summary="Style nit")),
        )

        suppressed, _adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )

        assert suppressed.review.must_fix_initial == verdict.review.must_fix_initial
        assert suppressed.review.should_fix == verdict.review.should_fix
        assert suppressed.review.agents_run == verdict.review.agents_run
        assert suppressed.review.deferred == verdict.review.deferred
        assert suppressed.is_terminal_snapshot == verdict.is_terminal_snapshot

    def test_suppression_emits_one_event_per_match(self) -> None:
        verdict = _verdict(_accepted(_make_finding()))

        apply_voided_suppression(verdict, [_make_voided_finding()], ticket_id=_TICKET)

        events = read_events(event_types=[OrchestratorEventType.REVIEW_FINDING_VOIDED])
        assert len(events) == 1
        assert events[0].correlation_id == _TICKET
        assert events[0].payload["file"] == "src/cw/foo.py"
        assert events[0].payload["severity"] == "MUST_FIX"
        assert (
            events[0].payload["operator_comment_id"]
            == "mattwwarren@2026-08-11T02:43:30Z"
        )
        assert events[0].payload["voided_at"] == "2026-08-11T02:43:30Z"
        assert events[0].payload["original_rationale"] == (
            "deliberate design choice, documented in the ADR"
        )

    def test_no_match_emits_no_event(self) -> None:
        verdict = _verdict(_accepted(_make_finding()))

        apply_voided_suppression(
            verdict, [_make_voided_finding(file="src/cw/other.py")], ticket_id=_TICKET
        )

        assert (
            read_events(event_types=[OrchestratorEventType.REVIEW_FINDING_VOIDED]) == []
        )

    @pytest.mark.parametrize(
        "voided_file", ["src/cw/foo.py", "src/cw/other.py"], ids=["match", "no_match"]
    )
    def test_unmatched_voided_count_is_preserved_not_written(
        self, voided_file: str
    ) -> None:
        """#2319: the count is the CLI's to stamp, not this shared seam's.

        The codex backend calls this same function, so it must carry the input
        value through on both return paths rather than computing one.
        """
        verdict = _verdict(_accepted(_make_finding()), unmatched_voided_count=4)

        suppressed, _adjudications = apply_voided_suppression(
            verdict, [_make_voided_finding(file=voided_file)], ticket_id=_TICKET
        )

        assert suppressed.unmatched_voided_count == 4


class TestVoidedFindingsBlockRoundTrip:
    """#1814: the ticket-comment JSON sentinel is machine-parsed, not prose."""

    def test_render_parse_round_trips(self) -> None:
        entries = [
            _make_voided_finding(),
            _make_voided_finding(
                severity="SHOULD_FIX",
                file="src/cw/bar.py",
                summary="Second void",
                evidence="def other():",
            ),
        ]

        assert parse_voided_findings_block([render_voided_findings_block(entries)]) == (
            entries
        )

    def test_render_embeds_its_own_header(self) -> None:
        rendered = render_voided_findings_block([_make_voided_finding()])

        assert rendered.startswith("## Voided Review Findings")
        assert "VOIDED-REVIEW-FINDINGS" in rendered

    def test_render_empty_list_writes_nothing(self) -> None:
        assert render_voided_findings_block([]) == ""

    def test_distinct_entries_across_comments_are_unioned(self) -> None:
        first = _make_voided_finding()
        second = _make_voided_finding(summary="Second void", evidence="def other():")

        parsed = parse_voided_findings_block(
            [
                f"prose\n\n{render_voided_findings_block([first])}",
                f"other prose\n\n{render_voided_findings_block([second])}",
            ]
        )

        assert parsed == [first, second]

    def test_repeated_entry_across_comments_is_deduplicated(self) -> None:
        entry = _make_voided_finding()
        body = render_voided_findings_block([entry])

        assert parse_voided_findings_block([body, body]) == [entry]

    @pytest.mark.parametrize(
        "body",
        [
            "",
            "no sentinel here at all",
            "<!-- VOIDED-REVIEW-FINDINGS\n{not json\nVOIDED-REVIEW-FINDINGS -->",
            "<!-- VOIDED-REVIEW-FINDINGS\n{}\nVOIDED-REVIEW-FINDINGS -->",
            # Valid JSON, wrong top-level shape (a bare list, not the
            # {"schema_version", "voided"} envelope).
            '<!-- VOIDED-REVIEW-FINDINGS\n["not", "an", "envelope"]\n'
            "VOIDED-REVIEW-FINDINGS -->",
            '<!-- VOIDED-REVIEW-FINDINGS\n{"voided": "not a list"}\n'
            "VOIDED-REVIEW-FINDINGS -->",
            '<!-- VOIDED-REVIEW-FINDINGS\n{"voided": [{"file": ""}]}\n'
            "VOIDED-REVIEW-FINDINGS -->",
            "<!-- VOIDED-REVIEW-FINDINGS\ntruncated with no closing",
        ],
    )
    def test_malformed_or_absent_sentinel_degrades_to_empty(self, body: str) -> None:
        assert parse_voided_findings_block([body]) == []

    def test_one_malformed_block_does_not_discard_a_valid_sibling(self) -> None:
        entry = _make_voided_finding()
        parsed = parse_voided_findings_block(
            [
                "<!-- VOIDED-REVIEW-FINDINGS\n{not json\nVOIDED-REVIEW-FINDINGS -->",
                render_voided_findings_block([entry]),
            ]
        )

        assert parsed == [entry]


class TestVoidedAndOrdinaryAdjudicationsCompose:
    """#1814/#1816/#1817 compose check — whichever of the three lands last.

    Re-verified at implementation time: #1816 landed as a test-only change to
    ``tests/test_review_findings.py`` and #1817 is still open, so neither
    sibling has contributed a compose test here and #1814 owns it.

    The specific coexistence risk: ``apply_voided_suppression`` auto-generates
    ``reject`` entries that the coordinating session then appends to its OWN
    ``ADJUDICATIONS`` array alongside its ordinary ``fix``/``defer`` entries.
    If the two erased each other, one finding's outcome would silently take
    the other's — the exact "two records disagree" defect this whole sprint
    has been closing.
    """

    def test_auto_generated_reject_and_ordinary_fix_coexist(self) -> None:
        voided_finding = _make_finding()
        fixed_finding = _make_finding(
            summary="A real bug the session fixed",
            evidence="def also_broken():",
            line_start=20,
            line_end=20,
        )
        verdict = _verdict(_accepted(voided_finding), _accepted(fixed_finding))

        suppressed, auto = apply_voided_suppression(
            verdict, [_make_voided_finding()], ticket_id=_TICKET
        )
        adjudications = [*auto, _adjudication(fixed_finding, outcome="fix")]
        stamped = apply_adjudication(suppressed, adjudications)

        assert stamped.accepted[0].disposition == "rejected"
        assert stamped.accepted[1].disposition == "fixed"
        assert stamped.blocking is False
        assert stamped.must_fix == []
        assert stamped.unmatched_adjudication_count == 0


#: Fixed clock text for round/date stamping assertions (#1840).
_STAMP_DATE = "2026-08-17T12:00:00Z"

# Split only to stay under the 88-column ruff limit; one line in the artifact.
_STAMPED_REJECTED_ROW = (
    f'- [round 1, {_STAMP_DATE}] src/cw/foo.py — "Bug here" — '
    "deliberate tradeoff, documented inline"
)

_RENDERED_STAMPED = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

Rejected (intentional / documented tradeoff):
{_STAMPED_REJECTED_ROW}

<!-- DEFERRED-REVIEW-FINDINGS
- severity: SHOULD_FIX
  summary: "Slow loop"
  file: src/cw/bar.py
  rationale: "handle when scale demands"
  round: 1
  recorded_at: {_STAMP_DATE}
DEFERRED-REVIEW-FINDINGS -->
"""

_RENDERED_LEGACY_ONLY_REJECTED = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

Rejected (intentional / documented tradeoff):
- src/cw/foo.py — "Bug here" — deliberate tradeoff, documented inline
"""

_RENDERED_LEGACY_ONLY_DEFERRED = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

<!-- DEFERRED-REVIEW-FINDINGS
- severity: SHOULD_FIX
  summary: "Slow loop"
  file: src/cw/bar.py
  rationale: "handle when scale demands"
DEFERRED-REVIEW-FINDINGS -->
"""

# One legacy (unstamped) rejected line and one round-stamped one, same file.
_RENDERED_MIXED_REJECTED = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

Rejected (intentional / documented tradeoff):
- src/cw/foo.py — "Bug here" — deliberate tradeoff, documented inline
- [round 2, {_STAMP_DATE}] src/cw/baz.py — "Other bug" — second-round call
"""

# A deferred entry carrying `round:` but no `recorded_at:` — matches neither
# the stamped shape (both lines required) nor the legacy shape (neither line).
_RENDERED_PARTIAL_STAMP = f"""# Deferred Review Findings
{_MD_PROVENANCE_COMMENT}

## Review adjudication

<!-- DEFERRED-REVIEW-FINDINGS
- severity: SHOULD_FIX
  summary: "Slow loop"
  file: src/cw/bar.py
  rationale: "handle when scale demands"
  round: 1
DEFERRED-REVIEW-FINDINGS -->
"""


def _stamped(entry: Adjudication, round_number: int = 1) -> Adjudication:
    """*entry* carrying the round/date context the CLI write path stamps on."""
    return entry.model_copy(update={"round": round_number, "recorded_at": _STAMP_DATE})


def _parsed_shape(entry: Adjudication) -> Adjudication:
    """*entry* reduced to the fields the rendered artifact actually preserves.

    The artifact records file/summary/rationale (plus severity for a deferred
    entry) and nothing else, so this is what a render → parse round-trip
    returns. Merge-level tests compare in this space so they exercise the same
    field values the CLI write path really merges.
    """
    update: dict[str, object] = {
        "line_start": None,
        "line_end": None,
        "evidence": "",
    }
    if entry.outcome == "reject":
        update["severity"] = REJECTED_ENTRY_SEVERITY
    return entry.model_copy(update=update)


class TestParseDeferredFindingsMd:
    """#1840: the artifact is read back so repeated calls can merge into it."""

    def test_round_trips_a_stamped_block_byte_for_byte(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_STAMPED)

        assert [e.outcome for e in entries] == ["reject", "defer"]
        assert entries[0].file == "src/cw/foo.py"
        assert entries[0].summary == "Bug here"
        assert entries[0].rationale == "deliberate tradeoff, documented inline"
        assert entries[0].round == 1
        assert entries[0].recorded_at == _STAMP_DATE
        assert entries[1].severity == "SHOULD_FIX"
        assert entries[1].round == 1
        assert entries[1].recorded_at == _STAMP_DATE
        assert render_deferred_findings_md(entries) == _RENDERED_STAMPED

    def test_rejected_only_block_parses(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_LEGACY_ONLY_REJECTED)

        assert len(entries) == 1
        assert entries[0].outcome == "reject"
        assert render_deferred_findings_md(entries) == _RENDERED_LEGACY_ONLY_REJECTED

    def test_deferred_only_block_parses(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_LEGACY_ONLY_DEFERRED)

        assert len(entries) == 1
        assert entries[0].outcome == "defer"
        assert render_deferred_findings_md(entries) == _RENDERED_LEGACY_ONLY_DEFERRED

    @pytest.mark.parametrize("text", ["", "   ", "\n\n  \n"])
    def test_empty_or_whitespace_text_yields_no_entries(self, text: str) -> None:
        assert parse_deferred_findings_md(text) == []

    def test_missing_title_raises(self) -> None:
        with pytest.raises(ValueError, match="Deferred Review Findings"):
            parse_deferred_findings_md("## Some other document\n\n- a bullet\n")

    def test_malformed_deferred_entry_raises(self) -> None:
        text = _RENDERED_LEGACY_ONLY_DEFERRED.replace(
            '  rationale: "handle when scale demands"\n', ""
        )
        with pytest.raises(ValueError, match="deferred-findings entry"):
            parse_deferred_findings_md(text)

    def test_foreign_markdown_raises(self) -> None:
        with pytest.raises(ValueError, match="Deferred Review Findings"):
            parse_deferred_findings_md('{"verdict": {"blocking": true}}')

    def test_malformed_rejected_line_raises_naming_the_line(self) -> None:
        text = _RENDERED_LEGACY_ONLY_REJECTED.replace(
            '- src/cw/foo.py — "Bug here" — deliberate tradeoff, documented inline',
            "- src/cw/foo.py has no delimiters at all",
        )
        with pytest.raises(ValueError, match="has no delimiters at all"):
            parse_deferred_findings_md(text)

    def test_legacy_shape_parses_as_unstamped_entries(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_LEGACY_ONLY_DEFERRED)

        assert entries[0].round is None
        assert entries[0].recorded_at == ""

    def test_legacy_rejected_line_uses_the_placeholder_severity(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_LEGACY_ONLY_REJECTED)

        assert entries[0].severity == REJECTED_ENTRY_SEVERITY
        assert entries[0].round is None
        assert entries[0].recorded_at == ""

    def test_partial_round_date_pair_raises(self) -> None:
        with pytest.raises(ValueError, match="deferred-findings entry"):
            parse_deferred_findings_md(_RENDERED_PARTIAL_STAMP)

    def test_legacy_and_stamped_rejected_lines_parse_together(self) -> None:
        entries = parse_deferred_findings_md(_RENDERED_MIXED_REJECTED)

        assert len(entries) == 2
        assert entries[0].round is None
        assert entries[0].recorded_at == ""
        assert entries[1].round == 2
        assert entries[1].recorded_at == _STAMP_DATE
        assert render_deferred_findings_md(entries) == _RENDERED_MIXED_REJECTED


class TestMergeDeferredAdjudications:
    """#1840: repeated adjudicate calls accumulate instead of clobbering."""

    def test_disjoint_entries_all_survive_prior_first(self) -> None:
        prior = [_stamped(_rejected_adj(), 1)]
        new = [_stamped(_deferred_adj(), 2)]

        merged = merge_deferred_adjudications(prior, new)

        assert merged == [prior[0], new[0]]

    def test_exact_duplicate_keeps_the_prior_entry_stamp(self) -> None:
        prior = [_stamped(_rejected_adj(), 1)]
        new = [_stamped(_rejected_adj(), 2)]

        merged = merge_deferred_adjudications(prior, new)

        assert len(merged) == 1
        assert merged[0].round == 1
        assert merged[0].recorded_at == _STAMP_DATE

    def test_empty_prior_returns_new_unchanged(self) -> None:
        new = [_stamped(_rejected_adj(), 1), _stamped(_deferred_adj(), 1)]

        assert merge_deferred_adjudications([], new) == new

    def test_legacy_entry_survives_a_render_round_trip_unchanged(self) -> None:
        legacy = _parsed_shape(_deferred_adj())
        new = _stamped(_parsed_shape(_rejected_adj()), 1)

        rendered = render_deferred_findings_md(
            merge_deferred_adjudications([legacy], [new])
        )

        assert '  rationale: "handle when scale demands"\nDEFERRED' in rendered
        assert "  round:" not in rendered
        assert _STAMPED_REJECTED_ROW in rendered
        assert parse_deferred_findings_md(rendered) == [new, legacy]

    def test_re_adjudicated_legacy_entry_is_not_restamped(self) -> None:
        legacy = _parsed_shape(_deferred_adj())
        new = _stamped(_parsed_shape(_deferred_adj()), 3)

        merged = merge_deferred_adjudications([legacy], [new])

        assert len(merged) == 1
        assert merged[0].round is None
        assert merged[0].recorded_at == ""

    def test_merge_deferred_adjudications_accumulates_on_outcome_flip(self) -> None:
        """An earlier REJECT and a later DEFER of one finding are two records."""
        rejected = _rejected_adj()
        flipped = rejected.model_copy(
            update={"outcome": "defer", "rationale": "handle when scale demands"}
        )

        merged = merge_deferred_adjudications(
            [_stamped(rejected, 1)], [_stamped(flipped, 2)]
        )

        assert len(merged) == 2
        assert [e.outcome for e in merged] == ["reject", "defer"]

    def test_distinct_same_round_entries_never_dedupe_against_each_other(
        self,
    ) -> None:
        """#1840: two distinct findings sharing text but not location both survive.

        Reproduces the fingerprint-collision five reviewers flagged: two
        genuinely different findings applied in the SAME call, sharing
        identical severity/file/summary/outcome/rationale but differing only
        by their original line (already stripped by the CLI's artifact-shape
        projection before this runs, per ``_artifact_entry``). Neither is in
        ``prior`` -- both must survive, not silently collapse to one.
        """
        one = _deferred_adj().model_copy(update={"line_start": None, "line_end": None})
        other = one.model_copy()  # genuinely distinct finding; identical fingerprint

        merged = merge_deferred_adjudications([], [one, other])

        assert merged == [one, other]

    def test_new_entries_still_dedupe_against_a_matching_prior_entry(self) -> None:
        """#1840: the fix must not weaken cross-round dedup -- only intra-*new*."""
        prior_entry = _stamped(_deferred_adj(), 1)
        same_content_new = _stamped(_deferred_adj(), 2)

        merged = merge_deferred_adjudications([prior_entry], [same_content_new])

        assert merged == [prior_entry]


# --- #2984: the decided-constraint contest marker -------------------------

_CONTEST = "Non-Goal 3 keeps plan entries out of the guard; a forbidden lock ships."
_CONTEST_RATIONALE = "contests a recorded non-goal; the harm is quoted in the finding"
_OUTCOME_DISPOSITION = {
    "fix": "fixed",
    "reject": "rejected",
    "defer": "deferred",
    "operator_action": "operator_actionable",
}


def _contest_entry(finding: Finding, outcome: str) -> Adjudication:
    rationale = "" if outcome == "fix" else _CONTEST_RATIONALE
    return _adjudication(finding, outcome=outcome, rationale=rationale)


def _contest_finding(severity: str, outcome: str) -> Finding:
    # A located `operator_action` entry is unrepresentable (#1817 validators),
    # so that outcome is exercised on a no_diff_anchor finding.
    if outcome == "operator_action":
        return _no_diff_anchor_finding(severity=severity, contests_decision=_CONTEST)
    return _make_finding(severity=severity, contests_decision=_CONTEST)


class TestDecidedConstraintContest:
    @pytest.mark.parametrize("outcome", ["fix", "reject", "defer", "operator_action"])
    def test_marked_must_fix_is_held_whatever_the_outcome(
        self, outcome: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _contest_finding("MUST_FIX", outcome)
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            verdict = apply_adjudication(
                _verdict(_accepted(finding)), [_contest_entry(finding, outcome)]
            )
        (af,) = verdict.accepted
        assert af.disposition == "operator_actionable"
        assert verdict.blocking is False
        overridden = _OUTCOME_DISPOSITION[outcome] != "operator_actionable"
        assert ("contests a decided constraint" in caplog.text) is overridden

    @pytest.mark.parametrize("outcome", ["fix", "reject", "defer"])
    def test_marked_should_fix_is_a_deferred_note_whatever_the_outcome(
        self, outcome: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _contest_finding("SHOULD_FIX", outcome)
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            verdict = apply_adjudication(
                _verdict(_accepted(finding)), [_contest_entry(finding, outcome)]
            )
        assert verdict.accepted[0].disposition == "deferred"
        overridden = _OUTCOME_DISPOSITION[outcome] != "deferred"
        assert ("contests a decided constraint" in caplog.text) is overridden

    def test_marked_must_fix_with_no_entry_stays_dropped_and_blocking(self) -> None:
        finding = _contest_finding("MUST_FIX", "defer")
        verdict = apply_adjudication(_verdict(_accepted(finding)), [])
        assert verdict.accepted[0].disposition == "dropped"
        assert verdict.blocking is True

    def test_unmarked_fix_is_unchanged(self) -> None:
        finding = _make_finding()
        verdict = apply_adjudication(
            _verdict(_accepted(finding)), [_adjudication(finding)]
        )
        assert verdict.accepted[0].disposition == "fixed"

    def test_matched_adjudications_excludes_an_overridden_entry(self) -> None:
        marked = _contest_finding("MUST_FIX", "reject")
        plain = _make_finding(file="src/cw/bar.py", summary="Plain")
        accepted = [_accepted(marked), _accepted(plain)]
        overridden = _contest_entry(marked, "reject")
        kept = _adjudication(plain, outcome="defer", rationale="later")
        assert matched_adjudications(accepted, [overridden, kept]) == [kept]

    def test_matched_adjudications_keeps_an_entry_the_stamp_agrees_with(
        self,
    ) -> None:
        marked = _contest_finding("SHOULD_FIX", "defer")
        entry = _contest_entry(marked, "defer")
        assert matched_adjudications([_accepted(marked)], [entry]) == [entry]

    def test_located_operator_action_entry_still_raises(self) -> None:
        finding = _make_finding(contests_decision=_CONTEST)
        with pytest.raises(ValidationError):
            _adjudication(
                finding, outcome="operator_action", rationale=_CONTEST_RATIONALE
            )


# ---------------------------------------------------------------------------
# RFC 0017 I1 (#3039): engine rows, fingerprint matching, engine_route refusal
# ---------------------------------------------------------------------------

_ENGINE_FP = "fp-000001"
_ENGINE_FP_2 = "fp-000002"


def _engine_finding(**overrides: object) -> Finding:
    """An engine-sourced finding anchored in the default diff."""
    kwargs: dict[str, object] = {
        "fingerprint": _ENGINE_FP,
        "rule_id": "style.naming",
        "source": "engine",
        "severity": "SHOULD_FIX",
    }
    kwargs.update(overrides)
    return _make_finding(**kwargs)


def _engine_na_finding(fingerprint: str, **overrides: object) -> Finding:
    """An engine finding with no diff anchor: every one shares the N/A location."""
    kwargs: dict[str, object] = {
        "fingerprint": fingerprint,
        "rule_id": "style.naming",
        "source": "engine",
        "severity": "SHOULD_FIX",
        "no_diff_anchor": True,
        "file": "N/A",
        "line_start": None,
        "line_end": None,
        "summary": f"Engine issue {fingerprint}",
        "evidence": "same evidence for every N/A finding",
    }
    kwargs.update(overrides)
    return _make_finding(**kwargs)


class TestEngineFingerprintMatching:
    def test_fingerprint_matching_beats_the_location_key(self) -> None:
        """An entry carrying a fingerprint ignores a drifted location."""
        finding = _engine_finding()
        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP,
            outcome="defer",
            rationale="deferred",
            line_start=999,
            line_end=999,
        )

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "deferred"
        assert result.unmatched_adjudication_count == 0

    def test_other_fingerprint_does_not_match_same_location(self) -> None:
        finding = _engine_finding()
        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP_2,
            outcome="defer",
            rationale="deferred",
        )

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "dropped"
        assert result.unmatched_adjudication_count == 1

    def test_entry_without_fingerprint_still_matches_by_location(self) -> None:
        finding = _engine_finding()
        entry = _adjudication(finding, outcome="defer", rationale="deferred")

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "deferred"

    def test_two_engine_findings_at_the_same_na_location_decide_independently(
        self,
    ) -> None:
        first = _engine_na_finding("fp-aaaa01")
        second = _engine_na_finding("fp-aaaa02")
        entries = [
            _adjudication(
                first,
                fingerprint="fp-aaaa01",
                outcome="operator_action",
                rationale=_OPERATOR_RATIONALE,
            ),
            _adjudication(
                second,
                fingerprint="fp-aaaa02",
                outcome="defer",
                rationale="not worth fixing now",
            ),
        ]

        result = apply_adjudication(
            _verdict(_accepted(first), _accepted(second)), entries
        )

        assert [af.disposition for af in result.accepted] == [
            "operator_actionable",
            "deferred",
        ]
        assert result.unmatched_adjudication_count == 0


class TestEngineOperatorActionValidatorsRelaxed:
    def test_should_fix_operator_action_allowed_with_fingerprint(self) -> None:
        finding = _engine_finding(severity="SHOULD_FIX")

        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP,
            outcome="operator_action",
            rationale=_OPERATOR_RATIONALE,
        )

        assert entry.outcome == "operator_action"
        assert entry.severity == "SHOULD_FIX"

    def test_anchored_file_operator_action_allowed_with_fingerprint(self) -> None:
        finding = _engine_finding(severity="MUST_FIX")

        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP,
            outcome="operator_action",
            rationale=_OPERATOR_RATIONALE,
        )

        assert entry.file == "src/cw/foo.py"
        assert entry.line_start == 10

    def test_builtin_should_fix_operator_action_still_refused(self) -> None:
        finding = _no_diff_anchor_finding(severity="SHOULD_FIX")

        with pytest.raises(ValidationError, match="MUST_FIX"):
            _adjudication(
                finding, outcome="operator_action", rationale=_OPERATOR_RATIONALE
            )

    def test_builtin_anchored_operator_action_still_refused(self) -> None:
        finding = _make_finding(severity="MUST_FIX")

        with pytest.raises(ValidationError, match="N/A"):
            _adjudication(
                finding, outcome="operator_action", rationale=_OPERATOR_RATIONALE
            )

    def test_applies_anchored_engine_operator_action(self) -> None:
        finding = _engine_finding(severity="MUST_FIX")
        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP,
            outcome="operator_action",
            rationale=_OPERATOR_RATIONALE,
        )

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "operator_actionable"


class TestEngineAdjudicationDump:
    def test_dump_excludes_new_defaults(self) -> None:
        dumped = _adjudication(_make_finding()).model_dump()

        assert "fingerprint" not in dumped
        assert "non_deferrable" not in dumped

    def test_dump_includes_set_values(self) -> None:
        entry = _adjudication(
            _engine_finding(),
            fingerprint=_ENGINE_FP,
            non_deferrable=True,
            outcome="operator_action",
            rationale=_OPERATOR_RATIONALE,
        )

        dumped = entry.model_dump()

        assert dumped["fingerprint"] == _ENGINE_FP
        assert dumped["non_deferrable"] is True

    def test_round_trips_through_json(self) -> None:
        entry = _adjudication(_engine_finding(), fingerprint=_ENGINE_FP)

        assert Adjudication.model_validate_json(entry.model_dump_json()) == entry


class TestEngineRouteRefusal:
    def test_reject_of_an_engine_finding_raises_and_stamps_nothing(self) -> None:
        from cw.review_engine import EngineRouteError

        engine = _engine_finding()
        builtin = _make_finding(line_start=11, line_end=11, summary="Other bug")
        verdict = _verdict(_accepted(engine), _accepted(builtin))
        entries = [
            _adjudication(builtin, outcome="reject", rationale="no"),
            _adjudication(
                engine, fingerprint=_ENGINE_FP, outcome="reject", rationale="nope"
            ),
        ]

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(verdict, entries)

        assert [r.code for r in excinfo.value.refusals] == ["engine_reject_forbidden"]
        assert excinfo.value.refusals[0].file == "src/cw/foo.py"
        assert excinfo.value.refusals[0].fingerprint == _ENGINE_FP
        assert str(excinfo.value) == (
            f"engine_route: engine_reject_forbidden: src/cw/foo.py: {_ENGINE_FP}"
        )
        # Pure on refusal: the input verdict is untouched.
        assert [af.disposition for af in verdict.accepted] == ["fixed", "fixed"]

    def test_must_fix_defer_refused_without_an_operator_defer(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _engine_finding(severity="MUST_FIX")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert [r.code for r in excinfo.value.refusals] == [
            "engine_must_fix_defer_requires_operator"
        ]

    def test_must_fix_defer_allowed_with_an_operator_defer(self) -> None:
        finding = _engine_finding(severity="MUST_FIX")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        result = apply_adjudication(
            _verdict(_accepted(finding)),
            [entry],
            operator_defers=frozenset({_ENGINE_FP}),
        )

        assert result.accepted[0].disposition == "deferred"
        assert result.blocking is False

    def test_operator_defer_for_another_fingerprint_does_not_help(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _engine_finding(severity="MUST_FIX")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with pytest.raises(EngineRouteError):
            apply_adjudication(
                _verdict(_accepted(finding)),
                [entry],
                operator_defers=frozenset({_ENGINE_FP_2}),
            )

    def test_coverage_rule_defer_refused(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _engine_finding(rule_id="coverage.missing_tests")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert [r.code for r in excinfo.value.refusals] == ["engine_non_deferrable"]

    def test_non_deferrable_adjudication_flag_refuses_defer(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _engine_finding()
        entry = _adjudication(
            finding,
            fingerprint=_ENGINE_FP,
            outcome="defer",
            rationale="later",
            non_deferrable=True,
        )

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert [r.code for r in excinfo.value.refusals] == ["engine_non_deferrable"]

    def test_should_fix_defer_applies(self) -> None:
        finding = _engine_finding(severity="SHOULD_FIX")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "deferred"

    def test_every_offending_row_is_listed(self) -> None:
        from cw.review_engine import EngineRouteError

        first = _engine_na_finding("fp-aaaa01")
        second = _engine_na_finding("fp-aaaa02")
        entries = [
            _adjudication(
                first, fingerprint="fp-aaaa01", outcome="reject", rationale="no"
            ),
            _adjudication(
                second, fingerprint="fp-aaaa02", outcome="reject", rationale="no"
            ),
        ]

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(first), _accepted(second)), entries)

        assert [r.fingerprint for r in excinfo.value.refusals] == [
            "fp-aaaa01",
            "fp-aaaa02",
        ]

    def test_builtin_findings_are_never_routed(self) -> None:
        finding = _make_finding()
        entry = _adjudication(finding, outcome="reject", rationale="false positive")

        result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "rejected"

    def test_unmatched_engine_reject_is_not_routed(self) -> None:
        """Only a MATCHED engine row is evaluated; a stray entry just goes unmatched."""
        finding = _engine_finding()
        stray = _adjudication(
            _engine_finding(fingerprint=_ENGINE_FP_2, line_start=11, line_end=11),
            fingerprint=_ENGINE_FP_2,
            outcome="reject",
            rationale="no",
        )

        result = apply_adjudication(_verdict(_accepted(finding)), [stray])

        assert result.unmatched_adjudication_count == 1


class TestEvidenceGapAdjudication:
    """#3793: a gap-marked finding is held whatever the adjudication outcome."""

    def test_marked_must_fix_is_held_with_gap_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _make_gap_finding()
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            verdict = apply_adjudication(
                _verdict(_accepted(finding)), [_adjudication(finding, outcome="fix")]
            )
        assert verdict.accepted[0].disposition == "operator_actionable"
        assert verdict.accepted[0].adjudicated_fix is False
        assert verdict.blocking is False
        assert "rests on an evidence gap" in caplog.text
        assert "contests a decided constraint" not in caplog.text

    def test_marked_must_fix_with_no_entry_stays_dropped(self) -> None:
        finding = _make_gap_finding()
        verdict = apply_adjudication(_verdict(_accepted(finding)), [])
        assert verdict.accepted[0].disposition == "dropped"
        assert verdict.blocking is True

    def test_unmarked_fix_is_unchanged(self) -> None:
        finding = _make_finding()
        verdict = apply_adjudication(
            _verdict(_accepted(finding)), [_adjudication(finding, outcome="fix")]
        )
        assert verdict.accepted[0].adjudicated_fix is True


class TestEvidenceGapEngineDefer:
    """#3822: a marked engine MUST_FIX ``coverage.*`` may defer; the stamp holds it."""

    def test_marked_coverage_must_fix_defer_is_held_not_refused(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        finding = _make_gap_finding(
            "MUST_FIX",
            rule_id="coverage.missing_tests",
            source="engine",
            fingerprint=_ENGINE_FP,
        )
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with caplog.at_level(logging.WARNING):
            result = apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert result.accepted[0].disposition == "operator_actionable"
        assert result.must_fix == []
        assert result.blocking is False
        assert any("evidence" in rec.getMessage() for rec in caplog.records)

    def test_unmarked_coverage_must_fix_defer_still_refused(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _engine_finding(severity="MUST_FIX", rule_id="coverage.missing_tests")
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert [r.code for r in excinfo.value.refusals] == ["engine_non_deferrable"]

    def test_marked_coverage_should_fix_defer_still_refused(self) -> None:
        from cw.review_engine import EngineRouteError

        finding = _make_gap_finding(
            "SHOULD_FIX",
            rule_id="coverage.missing_tests",
            source="engine",
            fingerprint=_ENGINE_FP,
        )
        entry = _adjudication(
            finding, fingerprint=_ENGINE_FP, outcome="defer", rationale="later"
        )

        with pytest.raises(EngineRouteError) as excinfo:
            apply_adjudication(_verdict(_accepted(finding)), [entry])

        assert [r.code for r in excinfo.value.refusals] == ["engine_non_deferrable"]
