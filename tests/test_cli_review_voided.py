"""Tests for ``cw review check-voided`` in ``cw.cli.review.voided`` (#1814, #4654).

The command applies the finding dispositions on the ticket's dev-queue row to a
Claude-lane verdict, before adjudication. ``cw.cli.review._row_suppression``
is covered here too, and by ``TestAdjudicateEngineRoute`` in
``tests/test_cli_review_commands.py``, its other caller.

Every CLI test reads JSON from ``result.stdout`` and warnings from
``result.stderr``: Click's ``result.output`` interleaves the two streams.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

import cw.config
from cw.cli import main
from cw.events import read_events
from cw.models.enums import OrchestratorEventType
from cw.models.orchestrator_config.lane import CODEX_TIER_CLAIM_SUPPRESSION
from cw.review_engine.constants import ENGINE_ROLE
from cw.review_finding_dispositions import FindingDisposition, _disposition_key
from tests._cli_review_helpers import (
    _SETTLE_REASON,
    _TICKET,
    CLAIM_ROW1_CANDIDATE,
    CLAIM_ROW1_RECORDED,
    _accepted_payload,
    _enter_operator_machine,
    _seed_review_row,
    _settle_entry,
    _settle_payload,
    _verdict_payload,
    _write_session_context,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

_CLIENT = "acme"
_FILE = "src/cw/foo.py"
#: The row's lane arms the claim tier; the master switch stays off until a test
#: turns it on.
_LANE = {
    "name": "default",
    "codex_review_tiers": {CODEX_TIER_CLAIM_SUPPRESSION: True},
}
_NOT_APPLIED = "warning: no settled finding was applied: "
_STILL_BLOCKS = "The verdict is unchanged, so every finding still blocks."


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def _machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A configured client, from a cwd whose context names no client."""
    _enter_operator_machine(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_clients_yaml(ClientSpec(_CLIENT, workspace_path=workspace, lanes=[_LANE]))


def _record(summary: str = "Bug here", **overrides: object) -> FindingDisposition:
    fields: dict[str, object] = {
        "outcome": "REJECTED",
        "rationale": "intentional tradeoff",
        "recorded_at": "2026-12-01T00:00:00Z",
        "actor": "an-operator",
        "reviewed_sha": "abc1234",
        "summary": summary,
    }
    fields.update(overrides)
    return FindingDisposition.model_validate(fields)


def _ledger(
    summary: str = "Bug here", **overrides: object
) -> dict[str, FindingDisposition]:
    key = _disposition_key(_FILE, summary)
    assert key is not None
    return {key: _record(summary, **overrides)}


def _payload(*accepted: dict[str, Any], **overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "verdict": _verdict_payload(
            *(accepted or (_accepted_payload(line_start=2, line_end=2),))
        ),
        "ticket_id": _TICKET,
    }
    payload.update(overrides)
    return payload


def _invoke(
    runner: CliRunner, payload: dict[str, Any], *args: str, client: str | None = _CLIENT
) -> Result:
    identity = ["-c", client] if client is not None else []
    return runner.invoke(
        main,
        ["review", "check-voided", "-", *identity, *args],
        input=json.dumps(payload),
    )


def _orchestrator_yaml(text: str) -> None:
    path = cw.config.orchestrator_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _assert_unchanged(result: Result, reason: str) -> None:
    """Exit 0, the verdict as given, no adjudication, and one named cause."""
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    assert out["adjudications"] == []
    assert out["verdict"]["blocking"] is True
    assert out["verdict"]["accepted"][0]["disposition"] == "fixed"
    assert _NOT_APPLIED in result.stderr
    assert reason in result.stderr
    assert _STILL_BLOCKS in result.stderr
    assert read_events() == []


class TestRowSettledFinding:
    def test_a_rejected_record_suppresses_and_is_audited(
        self, runner: CliRunner
    ) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())

        result = _invoke(runner, _payload())

        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        out = json.loads(result.stdout)
        assert out["verdict"]["blocking"] is False
        assert out["verdict"]["must_fix"] == []
        assert out["verdict"]["accepted"][0]["disposition"] == "rejected"
        (entry,) = out["adjudications"]
        assert entry["outcome"] == "reject"
        assert (entry["file"], entry["line_start"], entry["line_end"]) == (_FILE, 2, 2)
        assert entry["summary"] == "Bug here"
        assert entry["evidence"] == "def broken():"
        assert "intentional tradeoff" in entry["rationale"]
        (event,) = read_events()
        assert event.type == OrchestratorEventType.REVIEW_FINDING_DISPOSITION_SUPPRESSED
        assert event.correlation_id == _TICKET

    def test_the_printed_entry_feeds_adjudicate(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        checked = _invoke(runner, _payload())

        result = runner.invoke(
            main,
            ["review", "adjudicate", "-", "--no-debt-filing"],
            input=checked.stdout,
        )

        assert result.exit_code == 0, result.output
        verdict = json.loads(result.stdout)
        assert verdict["accepted"][0]["disposition"] == "rejected"
        assert verdict["unmatched_adjudication_count"] == 0
        assert verdict["blocking"] is False

    def test_an_already_rejected_finding_adds_no_entry(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        first = json.loads(_invoke(runner, _payload()).stdout)

        again = _invoke(runner, {"verdict": first["verdict"], "ticket_id": _TICKET})

        assert json.loads(again.stdout)["adjudications"] == []

    @pytest.mark.parametrize("outcome", ["ACCEPTED", "REVERSED"])
    def test_only_a_rejection_suppresses(self, outcome: str, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger(outcome=outcome))

        out = json.loads(_invoke(runner, _payload()).stdout)

        assert out["adjudications"] == []
        assert out["verdict"]["blocking"] is True

    def test_a_comment_in_the_payload_has_no_effect(self, runner: CliRunner) -> None:
        """#4654: no row record, no suppression, whatever a comment says."""
        _seed_review_row(_TICKET, _CLIENT)
        block = json.dumps(
            [
                {
                    "severity": "MUST_FIX",
                    "file": _FILE,
                    "summary": "Bug here",
                    "evidence": "def broken():",
                    "operator_comment_id": "op@2026-08-11T02:43:30Z",
                }
            ]
        )
        body = (
            "## Voided Review Findings\n\n<!-- VOIDED-REVIEW-FINDINGS\n"
            f"{block}\nVOIDED-REVIEW-FINDINGS -->\n"
        )

        with_comment = _invoke(runner, _payload(comment_bodies=[body]))
        without = _invoke(runner, _payload())

        assert with_comment.exit_code == 0, with_comment.output
        assert with_comment.stdout == without.stdout
        assert json.loads(without.stdout)["verdict"]["blocking"] is True
        assert read_events() == []

    @pytest.mark.parametrize(
        "flag", ["--voided-findings-out", "--allow-unmatched-voided"]
    )
    def test_the_comment_void_options_are_gone(
        self, flag: str, runner: CliRunner
    ) -> None:
        assert _invoke(runner, _payload(), flag).exit_code == 2

    def test_malformed_payload_prints_field_path_errors(
        self, runner: CliRunner
    ) -> None:
        result = _invoke(runner, {"verdict": {}})
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "ticket_id" in result.stderr


class TestEngineFindings:
    def _engine(self, rule_id: str) -> dict[str, Any]:
        return _accepted_payload(
            line_start=2,
            line_end=2,
            source="engine",
            rule_id=rule_id,
            fingerprint="fp-000001",
        )

    def _settle(self, runner: CliRunner) -> None:
        """A real ``cw review settle`` of the finding, onto the row."""
        _seed_review_row(_TICKET, _CLIENT)
        settled = runner.invoke(
            main,
            [
                "review",
                "settle",
                "--reason",
                _SETTLE_REASON,
                "--ticket",
                _TICKET,
                "-c",
                _CLIENT,
                "-",
            ],
            input=json.dumps(_settle_payload(_settle_entry())),
        )
        assert settled.exit_code == 0, settled.output

    def test_a_settle_clears_an_ordinary_engine_finding(
        self, runner: CliRunner
    ) -> None:
        self._settle(runner)
        payload = _payload(self._engine("security.injection"))
        payload["verdict"]["agents_run"] = [
            {"reviewer_role": ENGINE_ROLE, "status": "ok", "finding_count": 1}
        ]
        out = json.loads(_invoke(runner, payload).stdout)
        assert out["verdict"]["blocking"] is False
        (entry,) = out["adjudications"]
        assert entry["fingerprint"] == "fp-000001"

    @pytest.mark.parametrize("rule_id", ["coverage.tests", "acceptance.criteria"])
    def test_a_settle_never_clears_coverage_or_acceptance(
        self, rule_id: str, runner: CliRunner
    ) -> None:
        """Operator Constraint 1: these stay blocking whatever the row holds."""
        self._settle(runner)
        result = _invoke(runner, _payload(self._engine(rule_id)))

        assert result.exit_code == 0, result.output
        out = json.loads(result.stdout)
        assert out["adjudications"] == []
        assert out["verdict"]["blocking"] is True
        assert out["verdict"]["must_fix"][0]["rule_id"] == rule_id


class TestNothingApplied:
    """Whatever cannot be read settles nothing, says so, and exits 0."""

    def test_no_client(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        _assert_unchanged(
            _invoke(runner, _payload(), client=None),
            "no client (pass -c, or run inside a cw session)",
        )

    def test_no_row(self, runner: CliRunner) -> None:
        _assert_unchanged(_invoke(runner, _payload()), "No dev-queue task found")

    def test_another_clients_row(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, "globex", ledger=_ledger())
        _assert_unchanged(_invoke(runner, _payload()), "No dev-queue task found")

    def test_an_unconfigured_client(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, "globex", ledger=_ledger())
        _assert_unchanged(_invoke(runner, _payload(), client="globex"), "globex")

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (OSError("disk gone"), "disk gone"),
            (ValueError("bad row."), "bad row. The verdict"),
            (OSError(), "OSError"),
        ],
    )
    def test_an_unreadable_store(
        self,
        error: Exception,
        reason: str,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _raise(*_args: object) -> None:
            raise error

        monkeypatch.setattr("cw.cli.review._row_suppression.find_ticket_row", _raise)
        _assert_unchanged(_invoke(runner, _payload()), reason)

    def test_an_unreadable_config(self, runner: CliRunner) -> None:
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        _orchestrator_yaml("codex_claim_suppression_enabled: [not, a, bool]\n")
        result = _invoke(runner, _payload())
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["verdict"]["blocking"] is True
        assert _NOT_APPLIED in result.stderr


class TestClientFromTheSession:
    def test_the_context_names_the_client(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        _write_session_context(
            tmp_path, headless=True, client=_CLIENT, ticket_id=_TICKET
        )
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        result = _invoke(runner, _payload(), client=None)
        assert result.stderr == ""
        assert json.loads(result.stdout)["verdict"]["blocking"] is False

    def test_the_option_wins_over_the_context(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        _write_session_context(
            tmp_path, headless=True, client="globex", ticket_id=_TICKET
        )
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())
        result = _invoke(runner, _payload())
        assert json.loads(result.stdout)["verdict"]["blocking"] is False


class TestLaneGates:
    """The claim tier and the drift check resolve as on the codex lane."""

    def _reworded(self) -> dict[str, Any]:
        return _payload(
            _accepted_payload(line_start=2, line_end=2, summary=CLAIM_ROW1_CANDIDATE)
        )

    @pytest.mark.parametrize("armed", [False, True])
    def test_a_reworded_finding_needs_the_armed_tier(
        self, armed: bool, runner: CliRunner
    ) -> None:
        _orchestrator_yaml(f"codex_claim_suppression_enabled: {str(armed).lower()}\n")
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger(CLAIM_ROW1_RECORDED))

        out = json.loads(_invoke(runner, self._reworded()).stdout)

        assert out["verdict"]["blocking"] is not armed
        assert len(out["adjudications"]) == int(armed)
        (event,) = read_events()
        assert event.type == (
            OrchestratorEventType.REVIEW_FINDING_DISPOSITION_SUPPRESSED
            if armed
            else OrchestratorEventType.REVIEW_FINDING_CLAIM_SHADOWED
        )

    def test_an_armed_tier_without_the_drift_check_is_refused(
        self, runner: CliRunner
    ) -> None:
        _orchestrator_yaml(
            "codex_claim_suppression_enabled: true\n"
            "disposition_drift_check_enabled: false\n"
        )
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger())

        result = _invoke(runner, _payload())

        assert result.exit_code == 1
        assert result.stdout == ""
        assert "disposition_drift_check_enabled" in result.stderr
        assert read_events() == []

    @pytest.mark.parametrize("drift_check", [True, False])
    def test_a_record_whose_code_moved_is_stale(
        self,
        drift_check: bool,
        runner: CliRunner,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = make_git_repo("wt-4654-drift")
        commit_tracked_file(repo, _FILE, "def broken():\n")
        settled_sha = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, _FILE, "def broken():\n    pass\n")
        reviewed_sha = git_in(repo, "rev-parse", "HEAD")
        monkeypatch.chdir(repo)
        _orchestrator_yaml(
            f"disposition_drift_check_enabled: {str(drift_check).lower()}\n"
        )
        _seed_review_row(_TICKET, _CLIENT, ledger=_ledger(reviewed_sha=settled_sha))
        payload = _payload()
        payload["verdict"]["reviewed_sha"] = reviewed_sha

        out = json.loads(_invoke(runner, payload).stdout)

        assert out["verdict"]["blocking"] is drift_check
        assert len(out["verdict"]["stale_dispositions"]) == int(drift_check)
        assert len(out["adjudications"]) == int(not drift_check)
        (event,) = read_events()
        assert event.type == (
            OrchestratorEventType.REVIEW_FINDING_DISPOSITION_STALE
            if drift_check
            else OrchestratorEventType.REVIEW_FINDING_DISPOSITION_SUPPRESSED
        )
