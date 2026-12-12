"""Tests for ``cw.large_tier_release`` (#4209), the large-tier release rule.

The setting resolves lane, then client, then ``approval``. Under
``attestation`` an attestation clears Step 4.0 only when all five conditions
hold; every guard below has a case that fails without it. Real git repos via
``make_approval_repo``; the three consumers' own wiring is tested beside them
(``test_cli_review_check_approval.py``, ``test_dispatch_review_approval_gate.py``
and ``test_repair_fence.py``).
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from cw import large_tier_release as ltr_mod
from cw import review_approval
from cw.large_tier_release import (
    ATTESTATION_FUTURE_SKEW,
    ATTESTATION_MAX_AGE,
    RULE_ATTESTATION_VALID,
    RULE_RELEASE_OFF,
    RULE_TIER_SMALL,
    ReleaseCheck,
    attestation_release_problem,
    check_attestation_release,
    configured_engine_skill,
    evaluate_large_tier_release,
    resolve_large_tier_release,
    rule_name,
    tolerance_resolver,
)
from cw.models import ClientConfig
from cw.models.client import ReviewConfig
from cw.models.orchestrator_config.lane import LaneConfig
from cw.models.review_attestation import (
    AttestationCounts,
    AttestationOverride,
    ReviewAttestation,
)
from cw.review_approval import (
    APPROVAL_ATTESTED,
    APPROVAL_MISSING,
    APPROVAL_NOT_REQUIRED,
    APPROVAL_RECORDED,
    APPROVAL_STALE,
    APPROVAL_UNREADABLE,
    APPROVAL_UNRESOLVED_TIER,
    ApprovalInputs,
    ApprovalVerdict,
    evaluate_review_approval,
    render_verdict_line,
)
from cw.review_convergence import MergeTolerance
from tests._review_approval_helpers import (
    ApprovalRepo,
    advance_main,
    head,
    make_approval_repo,
    sync_merge,
)
from tests._review_attestation_helpers import REVIEW_CLIENT, attestation_for
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models.large_tier_release import LargeTierRelease

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ENGINE = "code-review"
SHA = "a" * 40
_TICKET = "T-1"
_OVERRIDE = AttestationOverride(
    kind="must_fix_override",
    actor="operator",
    reason="r",
    recorded_at="2026-11-01T00:00:00Z",
)


def _client(
    tmp_path: Path,
    *,
    lanes: list[LaneConfig] | None = None,
    release: str | None = None,
    engine: str | None = ENGINE,
) -> ClientConfig:
    review: dict[str, object] = {"convergence": "clean"}
    if engine is not None:
        review["engine"] = {"skill": engine}
    return ClientConfig.model_validate(
        {
            "name": REVIEW_CLIENT,
            "workspace_path": tmp_path,
            "review": ReviewConfig.model_validate(review),
            "lanes": [] if lanes is None else lanes,
            "large_tier_release": release,
        }
    )


def _att(**overrides: object) -> ReviewAttestation:
    fields: dict[str, object] = {"engine": ENGINE, "written_at": NOW}
    fields.update(overrides)
    return attestation_for(SHA, **fields)


# --- resolution -----------------------------------------------------------------


class TestResolve:
    def test_no_client_is_the_default(self) -> None:
        assert tuple(resolve_large_tier_release(None, "default")) == (
            "approval",
            "default",
        )

    def test_nothing_set_is_the_default(self, tmp_path: Path) -> None:
        client = _client(tmp_path, lanes=[LaneConfig(name="a")])
        assert tuple(resolve_large_tier_release(client, "a")) == (
            "approval",
            "default",
        )

    def test_client_default_applies_to_every_lane(self, tmp_path: Path) -> None:
        client = _client(tmp_path, lanes=[LaneConfig(name="a")], release="off")
        assert tuple(resolve_large_tier_release(client, "a")) == ("off", "client")
        assert tuple(resolve_large_tier_release(client, "undeclared")) == (
            "off",
            "client",
        )

    def test_lane_wins_over_the_client(self, tmp_path: Path) -> None:
        client = _client(
            tmp_path,
            lanes=[
                LaneConfig(name="a", large_tier_release="attestation"),
                LaneConfig(name="b"),
            ],
            release="off",
        )
        assert tuple(resolve_large_tier_release(client, "a")) == (
            "attestation",
            "lane",
        )
        assert tuple(resolve_large_tier_release(client, "b")) == ("off", "client")

    def test_lane_can_restore_the_default_under_a_client_default(
        self, tmp_path: Path
    ) -> None:
        client = _client(
            tmp_path,
            lanes=[LaneConfig(name="a", large_tier_release="approval")],
            release="attestation",
        )
        assert tuple(resolve_large_tier_release(client, "a")) == ("approval", "lane")

    def test_an_undeclared_implicit_default_lane_reads_the_client(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path, release="attestation")
        assert tuple(resolve_large_tier_release(client, "default")) == (
            "attestation",
            "client",
        )

    def test_unknown_value_is_refused_at_config_load(self) -> None:
        with pytest.raises(ValueError, match="large_tier_release"):
            LaneConfig.model_validate({"name": "a", "large_tier_release": "always"})


def test_configured_engine_skill(tmp_path: Path) -> None:
    assert configured_engine_skill(_client(tmp_path)) == ENGINE
    assert configured_engine_skill(_client(tmp_path, engine=None)) is None
    assert configured_engine_skill(None) is None


class TestToleranceResolver:
    """The merge tolerance for a move past an attested head, with the row's base."""

    def _patch(self, monkeypatch: pytest.MonkeyPatch, tolerance: object) -> None:
        monkeypatch.setattr(
            ltr_mod, "review_move_tolerance", lambda *_a, **_kw: tolerance
        )

    def test_no_worktree_is_strict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch(monkeypatch, MergeTolerance("main"))
        assert tolerance_resolver(_client(tmp_path), None, "release")("a" * 40) is None

    def test_a_strict_client_stays_strict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch(monkeypatch, None)
        resolver = tolerance_resolver(_client(tmp_path), tmp_path, "release")
        assert resolver("a" * 40) is None

    def test_the_rows_base_names_the_merge_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch(monkeypatch, MergeTolerance("main"))
        resolver = tolerance_resolver(_client(tmp_path), tmp_path, "release/1")
        assert resolver("a" * 40) == MergeTolerance("release/1")

    def test_no_base_keeps_the_clients_default_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch(monkeypatch, MergeTolerance("main"))
        for base in (None, ""):
            resolver = tolerance_resolver(_client(tmp_path), tmp_path, base)
            assert resolver("a" * 40) == MergeTolerance("main")


# --- the four attestation conditions that need no git ---------------------------


class TestAttestationReleaseProblem:
    def _problem(
        self, att: ReviewAttestation, *, engine: str | None = ENGINE
    ) -> str | None:
        return attestation_release_problem(att, configured_engine=engine, now=NOW)

    def test_a_clean_engine_backed_attestation_has_no_problem(self) -> None:
        assert self._problem(_att()) is None

    def test_engineless_attestation_never_counts(self) -> None:
        assert "no review engine" in (self._problem(_att(engine=None)) or "")

    def test_engineless_never_counts_even_when_the_client_has_no_engine(self) -> None:
        problem = self._problem(_att(engine=None), engine=None)
        assert "no review engine" in (problem or "")

    def test_client_without_an_engine_never_releases(self) -> None:
        problem = self._problem(_att(), engine=None)
        assert "configures no review engine" in (problem or "")

    def test_another_engine_does_not_count(self) -> None:
        problem = self._problem(_att(engine="other-skill"))
        assert problem is not None
        assert "'other-skill'" in problem
        assert "'code-review'" in problem

    def test_failed_verdict(self) -> None:
        assert "not PASS" in (self._problem(_att(verdict="FAIL")) or "")

    def test_unresolved_must_fix(self) -> None:
        problem = self._problem(_att(counts=AttestationCounts(must_fix=1)))
        assert problem is not None
        assert "1 unresolved MUST_FIX" in problem

    def test_should_fix_alone_does_not_block(self) -> None:
        assert self._problem(_att(counts=AttestationCounts(should_fix=3))) is None

    def test_any_override_blocks(self) -> None:
        problem = self._problem(_att(overrides=[_OVERRIDE]))
        assert problem is not None
        assert "1 operator override" in problem

    def test_exactly_fourteen_days_old_still_counts(self) -> None:
        assert self._problem(_att(written_at=NOW - ATTESTATION_MAX_AGE)) is None

    def test_older_than_fourteen_days_does_not(self) -> None:
        old = NOW - ATTESTATION_MAX_AGE - timedelta(seconds=1)
        problem = self._problem(_att(written_at=old))
        assert problem is not None
        assert "the limit is 14" in problem

    def test_future_dated_within_skew_counts(self) -> None:
        assert self._problem(_att(written_at=NOW + ATTESTATION_FUTURE_SKEW)) is None

    def test_future_dated_beyond_skew_does_not(self) -> None:
        future = NOW + ATTESTATION_FUTURE_SKEW + timedelta(seconds=1)
        assert "future" in (self._problem(_att(written_at=future)) or "")


# --- all five conditions with a real head ---------------------------------------


@pytest.fixture
def repo(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> ApprovalRepo:
    return make_approval_repo(make_git_repo_with_origin, "wt-release")


def _engine_att(repo: ApprovalRepo, **overrides: object) -> ReviewAttestation:
    fields: dict[str, object] = {"engine": ENGINE, "written_at": NOW}
    fields.update(overrides)
    return attestation_for(repo.approved, **fields)


def _no_tolerance(_sha: str) -> MergeTolerance | None:
    return None


def _check(
    repo: ApprovalRepo,
    raw: object,
    *,
    ticket: str | None = _TICKET,
    engine: str | None = ENGINE,
    head_sha: str | None = None,
    tolerance: Callable[[str], MergeTolerance | None] = _no_tolerance,
) -> ReleaseCheck:
    return check_attestation_release(
        raw,
        expected_ticket=ticket,
        expected_client=REVIEW_CLIENT,
        configured_engine=engine,
        repo=repo.worktree,
        head_sha=head(repo.worktree) if head_sha is None else head_sha,
        merge_tolerance_for=tolerance,
        renumber_patterns=(),
        now=NOW,
    )


def _dump(att: ReviewAttestation) -> dict[str, object]:
    return att.model_dump(mode="json")


class TestCheckAttestationRelease:
    def test_all_five_conditions_release(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo)))
        assert checked.released, checked.reason

    def test_a_stale_head_does_not(self, repo: ApprovalRepo) -> None:
        att = _engine_att(repo)
        (repo.worktree / "new.py").write_text("x = 1\n", encoding="utf-8")
        git_in(repo.worktree, "add", "new.py")
        git_in(repo.worktree, "commit", "-m", "new work")

        checked = _check(repo, _dump(att))

        assert not checked.released
        assert "untolerated_commit" in checked.reason

    def test_a_non_ancestor_head_does_not(self, repo: ApprovalRepo) -> None:
        att = attestation_for("b" * 40, engine=ENGINE, written_at=NOW)
        checked = _check(repo, _dump(att))
        assert not checked.released
        assert "attestation check is invalid:" in checked.reason

    def test_a_null_engine_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo, engine=None)))
        assert not checked.released
        assert "no review engine" in checked.reason

    def test_a_mismatched_engine_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo)), engine="another-skill")
        assert not checked.released
        assert "another-skill" in checked.reason

    def test_a_failed_verdict_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo, verdict="FAIL")))
        assert not checked.released
        assert "verdict_not_pass" in checked.reason

    def test_unresolved_must_fix_does_not(self, repo: ApprovalRepo) -> None:
        att = _engine_att(repo, counts=AttestationCounts(must_fix=2))
        checked = _check(repo, _dump(att))
        assert not checked.released
        assert "2 unresolved MUST_FIX" in checked.reason

    def test_an_override_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo, overrides=[_OVERRIDE])))
        assert not checked.released
        assert "override" in checked.reason

    def test_an_old_attestation_does_not(self, repo: ApprovalRepo) -> None:
        old = NOW - ATTESTATION_MAX_AGE - timedelta(days=1)
        checked = _check(repo, _dump(_engine_att(repo, written_at=old)))
        assert not checked.released
        assert "days ago" in checked.reason

    def test_another_tickets_attestation_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, _dump(_engine_att(repo)), ticket="T-other")
        assert not checked.released
        assert "wrong_ticket" in checked.reason

    def test_an_unreadable_head_does_not(self, repo: ApprovalRepo) -> None:
        # A real head is resolved by default; pass an unresolvable one explicitly.
        checked = check_attestation_release(
            _dump(_engine_att(repo)),
            expected_ticket=_TICKET,
            expected_client=REVIEW_CLIENT,
            configured_engine=ENGINE,
            repo=repo.worktree,
            head_sha=None,
            merge_tolerance_for=_no_tolerance,
            renumber_patterns=(),
            now=NOW,
        )
        assert not checked.released
        assert "head_unreadable" in checked.reason

    def test_garbage_does_not(self, repo: ApprovalRepo) -> None:
        assert not _check(repo, {"bogus": 1}).released

    def test_a_missing_attestation_does_not(self, repo: ApprovalRepo) -> None:
        checked = _check(repo, None)
        assert not checked.released
        assert "invalid:missing" in checked.reason

    def test_a_tolerated_default_merge_keeps_it_valid(
        self, repo: ApprovalRepo, tmp_path: Path
    ) -> None:
        att = _engine_att(repo)
        advance_main(repo.origin, repo.worktree, tmp_path / "side", "main_only.py")
        sync_merge(repo.worktree)

        strict = _check(repo, _dump(att))
        tolerant = _check(
            repo, _dump(att), tolerance=lambda _sha: MergeTolerance("main")
        )

        assert not strict.released
        assert tolerant.released, tolerant.reason


# --- the shared predicate --------------------------------------------------------


def _inputs(tier: str | None = "large") -> ApprovalInputs:
    return ApprovalInputs(tier, None, None, "main")


class _Probe:
    """A lazy attestation probe that counts its calls."""

    def __init__(self, result: ReleaseCheck) -> None:
        self.result = result
        self.calls = 0

    def __call__(self) -> ReleaseCheck:
        self.calls += 1
        return self.result


def _verdict(
    repo: ApprovalRepo,
    *,
    release: LargeTierRelease,
    probe: _Probe | None,
    inputs: ApprovalInputs | None = None,
    head_sha: str | None = None,
) -> ApprovalVerdict:
    return evaluate_large_tier_release(
        inputs or _inputs(),
        release=release,
        attestation=probe,
        repo=repo.worktree,
        head_sha=head_sha or head(repo.worktree),
    )


class TestEvaluate:
    def test_default_parks_a_large_ticket_with_no_approval(
        self, repo: ApprovalRepo
    ) -> None:
        probe = _Probe(ReleaseCheck(True, "would release"))

        verdict = _verdict(repo, release="approval", probe=probe)

        assert verdict.token == APPROVAL_MISSING
        assert probe.calls == 0

    def test_default_verdict_is_the_unchanged_approval_verdict(
        self, repo: ApprovalRepo
    ) -> None:
        plain = evaluate_review_approval(
            _inputs(), repo=repo.worktree, head_sha=head(repo.worktree)
        )
        assert _verdict(repo, release="approval", probe=None) == plain

    def test_attestation_releases_a_large_ticket_with_no_approval(
        self, repo: ApprovalRepo
    ) -> None:
        probe = _Probe(ReleaseCheck(True, "attestation covers head"))

        verdict = _verdict(repo, release="attestation", probe=probe)

        assert verdict.token == APPROVAL_ATTESTED
        assert verdict.passed
        assert "attestation covers head" in verdict.detail
        assert "approval was missing" in verdict.detail
        assert probe.calls == 1

    def test_attested_prints_the_recorded_line(self, repo: ApprovalRepo) -> None:
        verdict = _verdict(
            repo, release="attestation", probe=_Probe(ReleaseCheck(True, "ok"))
        )
        assert render_verdict_line(verdict) == "REVIEW_APPROVAL_RECORDED"

    def test_a_failed_condition_parks_as_today_with_the_reason(
        self, repo: ApprovalRepo
    ) -> None:
        probe = _Probe(ReleaseCheck(False, "the attestation's verdict is 'FAIL'"))

        verdict = _verdict(repo, release="attestation", probe=probe)

        assert verdict.token == APPROVAL_MISSING
        assert not verdict.passed
        assert "attestation does not release: the attestation's verdict" in (
            verdict.detail
        )
        assert render_verdict_line(verdict).startswith(
            "REVIEW_APPROVAL_PARK: missing — "
        )

    def test_a_stale_approval_is_also_released_by_an_attestation(
        self, repo: ApprovalRepo
    ) -> None:
        stale = ApprovalInputs("large", "operator", "c" * 40, "main")
        probe = _Probe(ReleaseCheck(True, "ok"))

        verdict = _verdict(repo, release="attestation", probe=probe, inputs=stale)

        assert verdict.token == APPROVAL_ATTESTED

    def test_a_recorded_approval_never_consults_the_attestation(
        self, repo: ApprovalRepo
    ) -> None:
        recorded = ApprovalInputs("large", "operator", repo.approved, "main")
        probe = _Probe(ReleaseCheck(False, "should not be asked"))

        verdict = _verdict(repo, release="attestation", probe=probe, inputs=recorded)

        assert verdict.token == APPROVAL_RECORDED
        assert probe.calls == 0

    def test_a_transient_git_fault_is_not_released(
        self, repo: ApprovalRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _timeout(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(["git"], 10)

        monkeypatch.setattr(review_approval, "run_git", _timeout)
        recorded = ApprovalInputs("large", "operator", repo.approved, "main")
        probe = _Probe(ReleaseCheck(True, "ok"))

        verdict = _verdict(repo, release="attestation", probe=probe, inputs=recorded)

        assert verdict.token == APPROVAL_UNREADABLE
        assert verdict.transient
        assert probe.calls == 0

    @pytest.mark.parametrize("release", ["attestation", "off"])
    def test_an_unresolved_tier_is_never_released(
        self, repo: ApprovalRepo, release: LargeTierRelease
    ) -> None:
        probe = _Probe(ReleaseCheck(True, "ok"))

        verdict = _verdict(repo, release=release, probe=probe, inputs=_inputs("medium"))

        assert verdict.token == APPROVAL_UNRESOLVED_TIER
        assert probe.calls == 0

    def test_attestation_mode_with_no_probe_parks(self, repo: ApprovalRepo) -> None:
        verdict = _verdict(repo, release="attestation", probe=None)
        assert verdict.token == APPROVAL_MISSING

    def test_off_passes_a_large_ticket_without_asking_anything(
        self, repo: ApprovalRepo
    ) -> None:
        probe = _Probe(ReleaseCheck(True, "ok"))

        verdict = _verdict(repo, release="off", probe=probe, head_sha=SHA)

        assert verdict.token == APPROVAL_NOT_REQUIRED
        assert verdict.passed
        assert "off" in verdict.detail
        assert probe.calls == 0

    @pytest.mark.parametrize("release", ["approval", "attestation", "off"])
    def test_small_tier_is_not_required_in_every_mode(
        self, repo: ApprovalRepo, release: LargeTierRelease
    ) -> None:
        verdict = _verdict(repo, release=release, probe=None, inputs=_inputs("small"))
        assert verdict.token == APPROVAL_NOT_REQUIRED


class TestRuleName:
    def test_names(self) -> None:
        attested = ApprovalVerdict(APPROVAL_ATTESTED, "x")
        assert rule_name(attested) == RULE_ATTESTATION_VALID
        assert rule_name(ApprovalVerdict(APPROVAL_RECORDED, "x")) == "approval_recorded"
        assert rule_name(ApprovalVerdict(APPROVAL_MISSING, "x")) == "park_missing"
        assert rule_name(ApprovalVerdict(APPROVAL_STALE, "x")) == "park_stale"

    def test_off_and_small_are_told_apart(self, repo: ApprovalRepo) -> None:
        off = _verdict(repo, release="off", probe=None)
        small = _verdict(repo, release="approval", probe=None, inputs=_inputs("small"))

        assert rule_name(off) == RULE_RELEASE_OFF
        assert rule_name(small) == RULE_TIER_SMALL
