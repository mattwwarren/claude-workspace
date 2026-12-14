"""The attested full/delta round counts (#4115, RFC 0022 R4).

Maps to ``src/cw/review_attestation_rounds.py``. Also pins the ``rounds`` field
of ``ReviewAttestation``, its clean-exit wiring, the ``--json`` key of
``cw review attestation check`` and the sign-off ``review rounds`` line.

Every expected value is a literal, never recomputed through
``round_read_mode`` or ``attested_rounds``. The whole file runs with git and
subprocesses wired to fail (the CLI section re-enables them for its own repo
fixture), so the counting and the builder are proven git-free.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

import cw.review_signoff as signoff_mod
from cw.dev_queue.review_attestation import (
    record_review_attestation,
    refresh_deferral_tickets,
)
from cw.models import MustFixOverride
from cw.models.engine_round import EngineRoundBasis, EngineRoundRecord
from cw.models.review_attestation import (
    AttestationDeferral,
    AttestationRounds,
    AttestedConfirmMode,
    ReviewAttestation,
    sorted_for_wire,
)
from cw.review_attestation_rounds import attested_rounds
from cw.review_convergence import (
    LEDGER_STATUS_IN_PROGRESS,
    ConvergenceLedger,
    record_delta_round,
    record_round,
)
from cw.review_signoff import (
    END_MARKER,
    build_debt_view,
    compose_body,
    friction_line,
    render_section,
)
from cw.tracker_post import PartPlan
from cw.tracker_post import plan_parts as real_plan_parts
from tests._review_attestation_helpers import (
    WRITTEN_AT,
    attestation_for,
    build_attested_setup,
    clean_sentinel,
    install_no_git_guard,
    review_row,
    write_attested,
)
from tests._review_convergence_helpers import (
    LOOP_BACKEND,
    NOW,
    ROSTER,
    confirmed_ledger,
    fresh_ledger,
    ledger_with_rounds,
    make_review_client,
    old_ledger_json,
    real_fix,
    record,
)
from tests._review_debt_helpers import _debt_record

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask
    from tests._review_attestation_helpers import AttestedSetup

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
HEAD = SHA_A
NO_DEBT = build_debt_view([], 0)
FULL = AttestedConfirmMode.FULL
DELTA = AttestedConfirmMode.DELTA
NONE = AttestedConfirmMode.NONE
SET_ROUNDS = AttestationRounds(full=2, delta=1, confirm=DELTA)
SET_WIRE: dict[str, object] = {"full": 2, "delta": 1, "confirm": "delta"}


@pytest.fixture
def no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    install_no_git_guard(monkeypatch)


# --- ledger builders ------------------------------------------------------------


def _delta_confirm_ledger(
    sha: str = "sha-0001", delta_sha: str = "sha-0002"
) -> ConvergenceLedger:
    """A codex-confirmed ledger closed by a clean delta-confirm round."""
    ledger, _ = record_delta_round(
        confirmed_ledger(sha=sha),
        backend="codex",
        reviewed_sha=delta_sha,
        findings=[],
        roster=ROSTER,
        now=NOW,
    )
    return ledger


def _basis_ledger(delta_basis: EngineRoundBasis | None) -> ConvergenceLedger:
    """A dirty full round, a clean round echoing *delta_basis*, then a confirm."""
    ledger = fresh_ledger(confirm="codex")
    full = EngineRoundBasis(mode="full", full_reason="first_round")
    ledger, _ = record(ledger, real_fix(), sha=SHA_A, basis=full)
    ledger, report = record(ledger, sha=SHA_C, basis=delta_basis)
    assert report.decision == "confirm_required"
    ledger, report = record(ledger, sha=SHA_C, kind="confirm")
    assert report.decision == "clean"
    return ledger


def _engine_review(basis: EngineRoundBasis) -> EngineRoundRecord:
    return EngineRoundRecord(
        basis=basis,
        diff_base=SHA_B,
        skill="s",
        skill_tree="t",
        acceptance_ids=[],
        findings=[],
    )


def _engine_loop(
    ledger: ConvergenceLedger, sha: str, basis: EngineRoundBasis, *, dirty: bool
) -> ConvergenceLedger:
    updated, _ = record_round(
        ledger,
        kind="loop",
        backend=LOOP_BACKEND,
        reviewed_sha=sha,
        findings=[real_fix()] if dirty else [],
        roster=ROSTER,
        now=NOW,
        engine=True,
        engine_review=_engine_review(basis),
    )
    return updated


def _engine_delta_ledger() -> ConvergenceLedger:
    """A legacy engine-delta: a ``loop`` round whose engine basis is delta."""
    ledger = fresh_ledger(confirm="codex")
    full = EngineRoundBasis(mode="full", full_reason="first_round")
    ledger = _engine_loop(ledger, SHA_A, full, dirty=True)
    delta = EngineRoundBasis(mode="delta", prior_head=SHA_A, prior_round=1)
    ledger = _engine_loop(ledger, SHA_C, delta, dirty=False)
    assert ledger.rounds[-1].kind == "loop"
    assert ledger.rounds[-1].basis is None
    ledger, report = record(ledger, sha=SHA_C, kind="confirm")
    assert report.decision == "clean"
    return ledger


def _reopened_epoch_ledger() -> ConvergenceLedger:
    """A prior epoch ending in a delta-confirm, reset, then a new full epoch."""
    prior = _delta_confirm_ledger()
    ledger = prior.model_copy(
        update={
            "epoch_start_round": len(prior.rounds),
            "status": LEDGER_STATUS_IN_PROGRESS,
            "stop_reason": None,
            "fix_cycles_used": 0,
        }
    )
    ledger, _ = record(ledger, real_fix(), sha="sha-0003")
    ledger, report = record(ledger, sha="sha-0004")
    assert report.decision == "confirm_required"
    ledger, report = record(ledger, sha="sha-0004", kind="confirm")
    assert report.decision == "clean"
    return ledger


# --- Section A: attested_rounds -------------------------------------------------


@pytest.mark.usefixtures("no_git")
class TestAttestedRounds:
    def test_all_full_legacy_ledger(self) -> None:
        assert attested_rounds(confirmed_ledger()) == AttestationRounds(
            full=2, delta=0, confirm=FULL
        )

    def test_no_confirm_round_reads_none(self) -> None:
        ledger = ledger_with_rounds([], confirm="none")
        assert ledger.status == "converged"
        assert attested_rounds(ledger) == AttestationRounds(
            full=1, delta=0, confirm=NONE
        )

    def test_built_in_delta_basis_counts_delta(self) -> None:
        delta = EngineRoundBasis(mode="delta", prior_head=SHA_A, prior_round=1)
        assert attested_rounds(_basis_ledger(delta)) == AttestationRounds(
            full=2, delta=1, confirm=FULL
        )

    def test_legacy_engine_delta_counts_delta(self) -> None:
        assert attested_rounds(_engine_delta_ledger()) == AttestationRounds(
            full=2, delta=1, confirm=FULL
        )

    def test_delta_confirm_reads_delta(self) -> None:
        assert attested_rounds(_delta_confirm_ledger()) == AttestationRounds(
            full=2, delta=1, confirm=DELTA
        )

    def test_latest_confirm_kind_round_wins(self) -> None:
        loop, confirm, delta = _delta_confirm_ledger().rounds
        ledger = _delta_confirm_ledger()
        reordered = ledger.model_copy(update={"rounds": [loop, delta, confirm]})
        assert attested_rounds(reordered).confirm is FULL
        assert attested_rounds(ledger).confirm is DELTA

    def test_only_the_current_epoch_counts(self) -> None:
        ledger = _reopened_epoch_ledger()
        assert len(ledger.rounds) == 6
        assert attested_rounds(ledger) == AttestationRounds(
            full=3, delta=0, confirm=FULL
        )

    def test_pre_change_ledger_reads_all_full(self) -> None:
        # The all-full reading is the R1 rule for a ledger that records no
        # basis, no engine basis and no delta round, not a blanket default.
        ledger = ConvergenceLedger.model_validate_json(old_ledger_json())
        assert attested_rounds(ledger) == AttestationRounds(
            full=1, delta=0, confirm=NONE
        )

    def test_skipped_basis_echo_reads_full(self) -> None:
        assert attested_rounds(_basis_ledger(None)) == AttestationRounds(
            full=3, delta=0, confirm=FULL
        )

    @pytest.mark.parametrize(
        ("build", "length"),
        [
            (confirmed_ledger, 2),
            (lambda: ledger_with_rounds([], confirm="none"), 1),
            (_engine_delta_ledger, 3),
            (_delta_confirm_ledger, 3),
            (_reopened_epoch_ledger, 3),
        ],
    )
    def test_counts_cover_every_round_of_the_epoch(
        self, build: Callable[[], ConvergenceLedger], length: int
    ) -> None:
        counted = attested_rounds(build())
        assert counted.full + counted.delta == length


# --- Section B: model serialization ---------------------------------------------


class TestRoundsField:
    def test_default_is_none_and_not_dumped(self) -> None:
        att = attestation_for(HEAD)
        assert att.rounds is None
        assert "rounds" not in att.model_dump(mode="json")
        assert '"rounds"' not in att.model_dump_json()

    def test_set_value_dumps_and_round_trips(self) -> None:
        att = attestation_for(HEAD, rounds=SET_ROUNDS)
        assert att.model_dump(mode="json")["rounds"] == SET_WIRE
        loaded = ReviewAttestation.model_validate_json(att.model_dump_json())
        assert loaded.rounds == SET_ROUNDS

    def test_unknown_confirm_mode_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            attestation_for(HEAD, rounds={"full": 1, "delta": 0, "confirm": "half"})

    def test_attestation_without_the_key_reads_not_reported(self) -> None:
        raw = attestation_for(HEAD).model_dump(mode="json")
        assert "rounds" not in raw
        assert ReviewAttestation.model_validate(raw).rounds is None

    def test_wire_sort_keeps_rounds(self) -> None:
        att = attestation_for(HEAD, rounds=SET_ROUNDS)
        assert sorted_for_wire(att).rounds == SET_ROUNDS


# --- Section C: the clean-exit write --------------------------------------------


def _write(
    task: TicketTask,
    *,
    client: ClientConfig | None,
    ledger: ConvergenceLedger | None,
    head: str = SHA_A,
    refresh_only: bool = False,
) -> ReviewAttestation | None:
    return record_review_attestation(
        task,
        last_result=clean_sentinel(head),
        engine_summary=None,
        ledger=ledger,
        client=client,
        now=WRITTEN_AT,
        refresh_only=refresh_only,
    )


@pytest.mark.usefixtures("no_git")
class TestCleanExitWrite:
    def test_delta_confirm_ledger_is_attested(self, tmp_path: Path) -> None:
        task = review_row(None)
        ledger = _delta_confirm_ledger(sha=SHA_A, delta_sha=SHA_B)
        att = _write(
            task, client=make_review_client(tmp_path), ledger=ledger, head=SHA_B
        )
        assert att is not None
        assert att.rounds == AttestationRounds(full=2, delta=1, confirm=DELTA)
        assert task.review_attestation == att

    def test_all_full_ledger_is_attested(self, tmp_path: Path) -> None:
        task = review_row(None)
        att = _write(
            task,
            client=make_review_client(tmp_path),
            ledger=confirmed_ledger(sha=SHA_A),
        )
        assert att is not None
        assert att.rounds == AttestationRounds(full=2, delta=0, confirm=FULL)

    def test_blocking_client_without_ledger_reports_none(self, tmp_path: Path) -> None:
        task = review_row(None)
        client = make_review_client(tmp_path, convergence="blocking")
        att = _write(task, client=client, ledger=None)
        assert att is not None
        assert att.rounds is None
        assert "rounds" not in att.model_dump(mode="json")

    @pytest.mark.parametrize("rounds", [None, SET_ROUNDS])
    def test_override_refresh_keeps_stored_rounds(
        self, rounds: AttestationRounds | None
    ) -> None:
        task = review_row(None, review_approved_sha=SHA_A)
        task.review_attestation = attestation_for(SHA_A, rounds=rounds)
        task.must_fix_override = MustFixOverride(
            actor="octo",
            reason="ship it",
            reviewed_sha=SHA_A,
            finding_ids=[],
            recorded_at=datetime(2026, 11, 8, 9, 0, tzinfo=UTC),
        )
        att = _write(task, client=None, ledger=None, refresh_only=True)
        assert att is not None
        assert [o.kind for o in att.overrides] == ["must_fix_override"]
        assert att.rounds == rounds

    @pytest.mark.parametrize("rounds", [None, SET_ROUNDS])
    def test_deferral_refresh_keeps_stored_rounds(
        self, rounds: AttestationRounds | None
    ) -> None:
        key = "a" * 64
        deferral = AttestationDeferral(debt_key=key, severity="SHOULD_FIX")
        task = review_row(
            None,
            review_attestation=attestation_for(
                SHA_A, deferrals=[deferral], rounds=rounds
            ),
            review_debt=[_debt_record(key=key)],
        )
        refreshed = refresh_deferral_tickets(task)
        assert refreshed is not None
        assert (refreshed.deferrals or [])[0].ticket_id == "101"
        assert refreshed.rounds == rounds


# --- Section D: `cw review attestation check --json` ----------------------------


@pytest.fixture
def setup(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> AttestedSetup:
    return build_attested_setup(tmp_path, make_git_repo_with_origin, "wt-rounds")


def _payload(setup: AttestedSetup, *extra: str) -> tuple[int, dict[str, object]]:
    result = setup.run("--json", *extra)
    return result.exit_code, json.loads(result.stdout)


class TestCheckJson:
    def test_valid_claim_carries_rounds(self, setup: AttestedSetup) -> None:
        write_attested(setup, attestation_overrides={"rounds": SET_ROUNDS})
        code, payload = _payload(setup)
        assert code == 0
        assert payload["valid"] is True
        assert payload["rounds"] == SET_WIRE
        assert list(payload)[-1] == "rounds"

    def test_invalid_claim_still_carries_rounds(self, setup: AttestedSetup) -> None:
        write_attested(setup, attestation_overrides={"rounds": SET_ROUNDS})
        code, payload = _payload(setup, "--ticket", "OTHER-1")
        assert code == 1
        assert payload["verdict"] == "invalid:wrong_ticket"
        assert payload["rounds"] == SET_WIRE

    def test_plain_stdout_stays_one_line(self, setup: AttestedSetup) -> None:
        write_attested(setup, attestation_overrides={"rounds": SET_ROUNDS})
        assert setup.run().stdout == "valid\n"
        assert setup.run("--ticket", "OTHER-1").stdout == "invalid:wrong_ticket\n"

    def test_load_level_invalid_has_null_rounds(self, setup: AttestedSetup) -> None:
        write_attested(
            setup, attestation_overrides={"rounds": SET_ROUNDS, "schema_version": 2}
        )
        code, payload = _payload(setup)
        assert code == 1
        assert payload["verdict"] == "invalid:schema_version"
        assert payload["rounds"] is None

    def test_attestation_without_rounds_has_null_key(
        self, setup: AttestedSetup
    ) -> None:
        code, payload = _payload(setup)
        assert code == 0
        assert "rounds" in payload
        assert payload["rounds"] is None


# --- Section E: the sign-off line -----------------------------------------------


def _lines(att: ReviewAttestation, *, with_lists: bool = True) -> list[str]:
    return render_section(att, pr_head=HEAD, debt=NO_DEBT, with_lists=with_lists).split(
        "\n"
    )


class TestSignoffLine:
    def test_line_follows_risk(self) -> None:
        lines = _lines(attestation_for(HEAD, rounds=SET_ROUNDS))
        assert lines[8] == "- risk: not reported"
        assert lines[9] == "- review rounds: 2 full, 1 delta (confirm round: delta)"
        assert lines[-1] == END_MARKER

    @pytest.mark.parametrize(
        ("rounds", "expected"),
        [
            (
                AttestationRounds(full=3, delta=0, confirm=FULL),
                "- review rounds: 3 full, 0 delta (confirm round: full)",
            ),
            (
                AttestationRounds(full=1, delta=0, confirm=NONE),
                "- review rounds: 1 full, 0 delta (confirm round: none)",
            ),
            (None, "- review rounds: not reported"),
        ],
    )
    def test_line_variants(
        self, rounds: AttestationRounds | None, expected: str
    ) -> None:
        assert _lines(attestation_for(HEAD, rounds=rounds))[9] == expected

    def test_list_less_form_keeps_the_line(self) -> None:
        lines = _lines(attestation_for(HEAD, rounds=SET_ROUNDS), with_lists=False)
        risk = lines.index("- risk: not reported")
        assert lines[risk + 1] == (
            "- review rounds: 2 full, 1 delta (confirm round: delta)"
        )
        for label in ("- acceptance", "- accepted debt", "- overrides"):
            assert not any(line.startswith(label) for line in lines)

    def test_truncated_body_keeps_the_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []

        def refuse_first(
            text: str, *, home: str, worktrees: Sequence[str], single: bool = False
        ) -> PartPlan:
            calls.append(1)
            plan = real_plan_parts(text, home=home, worktrees=worktrees, single=single)
            if len(calls) == 1:
                return PartPlan(bodies=plan.bodies, redacted=plan.redacted, fits=False)
            return plan

        monkeypatch.setattr(signoff_mod, "plan_parts", refuse_first)
        result = compose_body(
            "# T\n",
            gate=attestation_for(HEAD, rounds=SET_ROUNDS),
            pr_head=HEAD,
            debt=NO_DEBT,
            home="/home/alice",
            worktrees=("/wt/anchor",),
        )
        assert friction_line("truncated") in result.frictions
        assert "- review rounds: 2 full, 1 delta (confirm round: delta)" in result.body
        assert "- overrides" not in result.body
