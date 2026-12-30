"""CLI tests for ``cw usage-report`` (#3551)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import click
import pytest
from click.testing import CliRunner, Result
from freezegun import freeze_time

from cw.cli import main
from cw.config import events_dir, state_dir, state_file
from cw.models import Stage
from cw.models.usage import (
    UsageStage,
    UsageState,
    UsageUnavailableReason,
)
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    IN_WINDOW,
    WINDOW_END,
    WINDOW_START,
    _archive,
    flow_session,
    jsonl,
    requeued,
    resolution,
    rollout_meta,
    rollout_reply,
    rollout_user,
    sentinel,
    spawned,
    write_rollout,
)
from tests._shared.session_seeding import (
    _make_claude_usage,
    _make_usage,
    _seed_sessions,
    _sess,
    _tot,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
_FROZEN = "2026-12-06T12:00:00Z"
_OLD = _NOW - timedelta(days=20)


def _run(*args: str) -> Result:
    with freeze_time(_FROZEN):
        return CliRunner().invoke(main, ["usage-report", *args])


def _json(*args: str) -> dict[str, object]:
    result = _run("--json", *args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def _sum_total(payload: dict[str, object], key: str) -> int:
    rows = payload[key]
    assert isinstance(rows, list)
    return sum(
        int(str(_obj(r)["input_tokens"])) + int(str(_obj(r)["output_tokens"]))
        for r in rows
    )


class TestReconciliation:
    def test_totals_reconcile_with_sum_of_session_usage_in_window(
        self, tmp_config_dir: Path
    ) -> None:
        in_window = [
            _sess(
                "a",
                _make_usage(
                    by_model={"m1": _tot(100, 10), "m2": _tot(7, 3)},
                    by_stage={UsageStage.IMPL: _tot(107, 13)},
                ),
            ),
            _sess(
                "b",
                _make_usage(
                    by_model={"m1": _tot(50, 5)},
                    by_stage={UsageStage.PLAN: _tot(50, 5)},
                ),
            ),
        ]
        out_of_window = _sess(
            "old", _make_usage(by_model={"m1": _tot(9999, 1)}), anchor=_OLD
        )
        _seed_sessions(*in_window, out_of_window)

        payload = _json()

        expected = sum(s.usage.total_tokens or 0 for s in in_window if s.usage)
        totals = _obj(payload["totals"])
        assert (
            int(str(totals["input_tokens"])) + int(str(totals["output_tokens"]))
            == expected
        )
        assert _sum_total(payload, "by_model") == expected
        assert _sum_total(payload, "by_stage") == expected
        assert _obj(payload["sessions"])["in_window"] == 2

    def test_excluded_sessions_counted_not_zero_summed(
        self, tmp_config_dir: Path
    ) -> None:
        _seed_sessions(
            _sess("a", _make_usage(by_model={"m": _tot(10, 5)})),
            _sess(
                "u",
                _make_usage(
                    state=UsageState.UNAVAILABLE,
                    unavailable_reason=UsageUnavailableReason.NO_OUTPUT,
                ),
            ),
            _sess("n", None),
        )

        payload = _json()

        counts = _obj(payload["sessions"])
        assert counts["in_window"] == 3
        assert counts["unavailable"] == 1
        assert counts["no_usage"] == 1
        assert counts["counted"] == 1
        assert _obj(counts["unavailable_by_reason"]) == {"no_output": 1}
        assert _obj(payload["totals"])["turns"] == 1
        assert _sum_total(payload, "by_model") == 15

    def test_reconciles_when_path_like_model_merges_into_other(
        self, tmp_config_dir: Path
    ) -> None:
        _seed_sessions(
            _sess(
                "a",
                _make_usage(
                    by_model={"/home/x/m.gguf": _tot(30, 3), "plain": _tot(10, 1)}
                ),
            )
        )

        payload = _json()

        models = payload["by_model"]
        assert isinstance(models, list)
        assert {_obj(r)["model"] for r in models} == {"other", "plain"}
        assert _sum_total(payload, "by_model") == 44
        totals = _obj(payload["totals"])
        assert (
            int(str(totals["input_tokens"])) + int(str(totals["output_tokens"])) == 44
        )


class TestRunGroups:
    def test_json_groups_by_version_and_effort_with_legacy_rows_under_null(
        self, tmp_config_dir: Path
    ) -> None:
        _seed_sessions(
            _sess(
                "new",
                _make_usage(by_model={"m": _tot(20, 5)}, effort_levels=["high"]),
                cw_version="1.2.0",
            ),
            _sess("legacy", _make_usage(by_model={"m": _tot(10, 1)})),
        )
        raw = json.loads(state_file().read_text())
        [legacy] = [s for s in raw["sessions"] if s["id"] == "legacy"]
        legacy.pop("cw_version", None)
        legacy["usage"].pop("effort_levels", None)
        state_file().write_text(json.dumps(raw))

        payload = _json()

        assert payload["identifiers_included"] is False
        for key, name, known in (
            ("by_cw_version", "cw_version", "1.2.0"),
            ("by_effort", "effort", "high"),
        ):
            rows = payload[key]
            assert isinstance(rows, list)
            assert [
                (r[name], r["sessions"], r["counted_sessions"], r["total_tokens"])
                for r in rows
            ] == [(known, 1, 1, 25), (None, 1, 1, 11)]


class TestWindowFlags:
    def test_days_flag(self, tmp_config_dir: Path) -> None:
        _seed_sessions(
            _sess(
                "a",
                _make_usage(by_model={"m": _tot(1, 1)}),
                anchor=_NOW - timedelta(days=3),
            ),
            _sess(
                "b",
                _make_usage(by_model={"m": _tot(1, 1)}),
                anchor=_NOW - timedelta(days=10),
            ),
        )
        assert _obj(_json("--days", "5")["sessions"])["in_window"] == 1
        assert _obj(_json("--days", "30")["sessions"])["in_window"] == 2

    def test_default_window_is_seven_days(self, tmp_config_dir: Path) -> None:
        _seed_sessions(
            _sess("a", None, anchor=_NOW - timedelta(days=6)),
            _sess("b", None, anchor=_NOW - timedelta(days=8)),
        )
        payload = _json()
        assert _obj(payload["sessions"])["in_window"] == 1
        assert _obj(payload["window"])["start"] == "2026-11-29T12:00:00+00:00"
        assert _obj(payload["window"])["end"] == "2026-12-06T12:00:00+00:00"

    def test_since_until_flags(self, tmp_config_dir: Path) -> None:
        _seed_sessions(
            _sess("a", None, anchor=datetime(2026, 12, 1, tzinfo=UTC)),
            _sess("b", None, anchor=datetime(2026, 12, 3, tzinfo=UTC)),
            _sess("c", None, anchor=datetime(2026, 12, 5, tzinfo=UTC)),
        )
        payload = _json(
            "--since",
            "2026-12-02T00:00:00+00:00",
            "--until",
            "2026-12-04T00:00:00+00:00",
        )
        assert _obj(payload["sessions"])["in_window"] == 1

    def test_since_with_days_is_usage_error_exit_2(self, tmp_config_dir: Path) -> None:
        result = _run("--since", "2026-12-01T00:00:00+00:00", "--days", "3")
        assert result.exit_code == 2
        assert "--days" in result.output

    def test_bad_since_exits_1_naming_the_flag(self, tmp_config_dir: Path) -> None:
        result = _run("--since", "yesterday-ish")
        assert result.exit_code == 1
        assert "Cannot parse --since value 'yesterday-ish'" in result.output

    def test_bad_until_exits_1_naming_the_flag(self, tmp_config_dir: Path) -> None:
        result = _run("--until", "nope")
        assert result.exit_code == 1
        assert "Cannot parse --until value 'nope'" in result.output

    def test_until_before_since_exits_1(self, tmp_config_dir: Path) -> None:
        result = _run(
            "--since",
            "2026-12-04T00:00:00+00:00",
            "--until",
            "2026-12-02T00:00:00+00:00",
        )
        assert result.exit_code == 1
        assert "until" in result.output

    def test_naive_since_warns_and_assumes_utc(self, tmp_config_dir: Path) -> None:
        _seed_sessions(_sess("a", None, anchor=datetime(2026, 12, 3, tzinfo=UTC)))
        result = _run("--json", "--since", "2026-12-01")
        assert result.exit_code == 0, result.output
        assert (
            "Warning: --since '2026-12-01' has no timezone; assuming UTC"
            in result.stderr
        )
        payload = json.loads(result.stdout)
        assert payload["window"]["start"] == "2026-12-01T00:00:00+00:00"


class TestOutput:
    def test_text_output_default(self, tmp_config_dir: Path) -> None:
        _seed_sessions(_sess("a", _make_usage(by_model={"m": _tot(100, 50)})))
        result = _run()
        assert result.exit_code == 0, result.output
        assert "By model" in result.stdout
        assert "150" in result.stdout
        assert "no price" in result.stdout
        assert "subagent spend is not included" in result.stdout

    def test_json_output_is_valid_and_versioned(self, tmp_config_dir: Path) -> None:
        _seed_sessions(_sess("a", _make_usage(by_model={"m": _tot(1, 1)})))
        payload = _json()
        assert payload["schema_version"] == 1
        assert payload["identifiers_included"] is False
        assert payload["includes_subagents"] is False

    def test_empty_state_reports_no_sessions(self, tmp_config_dir: Path) -> None:
        result = _run()
        assert result.exit_code == 0, result.output
        assert "no sessions in window" in result.stdout

    def test_pipeline_stage_cost_end_to_end(self, tmp_config_dir: Path) -> None:
        _seed_sessions(
            _sess(
                "c",
                _make_claude_usage(
                    _tot(1000, 0), start_context_tokens=100, subagent_transcripts=1
                ),
                stage=Stage.REVIEW,
                anchor=_NOW - timedelta(days=1),
            ),
            _sess(
                "x",
                _make_usage(by_model={"gpt-5": _tot(400, 4)}),
                stage=Stage.REVIEW,
                anchor=_NOW - timedelta(days=1),
            ),
            _sess(
                "u",
                _make_usage(state=UsageState.UNAVAILABLE),
                stage=Stage.REVIEW,
                anchor=_NOW - timedelta(days=1),
            ),
            _sess(
                "old",
                _make_claude_usage(_tot(9999, 0)),
                stage=Stage.REVIEW,
                anchor=_NOW - timedelta(days=10),
            ),
        )

        attribution = _obj(_json("--days", "3")["attribution"])

        rows = attribution["by_pipeline_stage"]
        assert isinstance(rows, list)
        (review,) = (_obj(r) for r in rows)
        assert review["stage"] == "review"
        assert (
            review["sessions"],
            review["costed_sessions"],
            review["unweighted_sessions"],
            review["no_usage_sessions"],
            review["tickets"],
        ) == (3, 1, 1, 1, 3)
        assert review["cost_units"] == pytest.approx(1000)
        assert review["carry_cost_units"] == pytest.approx(200)
        assert review["carry_share"] == pytest.approx(0.2)
        assert _obj(attribution["total"])["stage"] == "all"

        result = _run("--days", "3")
        assert result.exit_code == 0, result.output
        assert (
            "Pipeline stage cost (input-token equivalents, not dollars):"
            in result.stdout
        )
        assert "estimated for 1 of 1 costed sessions" in result.stdout
        assert "  all " in result.stdout

    def test_help_paragraph_names_the_pipeline_stage_cost(self) -> None:
        command = main.get_command(click.Context(main), "usage-report")
        assert command is not None
        assert command.help is not None
        collapsed = " ".join(command.help.split())
        assert (
            "Sums the usage recorded on each session in the window (placed by its"
            " completion time, else its start time). Dollars are shown per model"
            " only, and only where a price was configured: no price is never shown"
            " as zero. A session whose usage is unavailable or unknown is counted,"
            " never summed as zero. The token tables leave out subagent spend. The"
            " pipeline stage cost section includes it, in input-token equivalents"
            " (not dollars) over Claude transcript records only, with start-context"
            " carry share, subagent share and sessions per ticket per stage."
        ) in collapsed
        assert "Subagent spend is not included." not in collapsed

    def test_usage_report_resolves_from_main_help(self) -> None:
        result = CliRunner().invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "usage-report" in result.output


class TestPrivacyContract:
    def _seed(self) -> None:
        _seed_sessions(
            _sess(
                "sess-secret-id",
                _make_usage(
                    by_model={"/home/secret/m.gguf": _tot(10, 5)},
                    by_stage={UsageStage.IMPL: _tot(10, 5)},
                ),
                name="secretclient/auto-dev/SECRET-77",
                client="secretclient",
                branch="feature/secret-branch",
                workspace_path=Path("/home/secret/workspace"),
                worktree_path=Path("/home/secret/worktree"),
                lane="secret-lane",
                stage=Stage.REVIEW,
            )
        )

    _SECRETS = (
        "secretclient",
        "SECRET-77",
        "sess-secret-id",
        "secret-branch",
        "/home/secret",
        "secret-lane",
        "m.gguf",
    )

    def test_default_text_has_no_client_ticket_or_path(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed()
        result = _run()
        assert result.exit_code == 0, result.output
        for needle in self._SECRETS:
            assert needle not in result.output
        assert str(tmp_config_dir) not in result.output

    def test_default_json_has_no_client_ticket_or_path(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed()
        result = _run("--json")
        assert result.exit_code == 0, result.output
        for needle in self._SECRETS:
            assert needle not in result.output
        payload = json.loads(result.stdout)
        assert "by_client" not in payload
        assert "by_ticket" not in payload

    def test_include_identifiers_adds_client_and_ticket_but_never_paths(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed()
        result = _run("--json", "--include-identifiers")
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["identifiers_included"] is True
        assert payload["by_client"][0]["client"] == "secretclient"
        assert payload["by_ticket"][0]["ticket"] == "SECRET-77"
        for needle in (
            "sess-secret-id",
            "secret-branch",
            "/home/secret/workspace",
            "/home/secret/worktree",
            "secret-lane",
            "secretclient/auto-dev",
        ):
            assert needle not in result.output

    def test_include_identifiers_still_redacts_path_like_model(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed()
        result = _run("--include-identifiers")
        assert result.exit_code == 0, result.output
        assert "/home/secret/m.gguf" not in result.stdout
        assert "other" in result.stdout
        assert "By client" in result.stdout
        assert "By ticket" in result.stdout


def _touch_archive(date: str) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / f"sessions.{date}.json").write_text("")


class TestArchiveNotice:
    def test_notice_on_stderr_when_archive_dated_in_or_after_window(
        self, tmp_config_dir: Path
    ) -> None:
        _touch_archive("2026-12-04")
        result = _run()
        assert result.exit_code == 0, result.output
        assert (
            "1 archived session files may hold in-window sessions; not read"
            in result.stderr
        )
        assert "archived session files" not in result.stdout

    def test_no_notice_when_archives_predate_window(self, tmp_config_dir: Path) -> None:
        _touch_archive("2026-10-01")
        result = _run()
        assert result.exit_code == 0, result.output
        assert "archived session files" not in result.stderr

    def test_json_field_archived_files_not_shown(self, tmp_config_dir: Path) -> None:
        _touch_archive("2026-12-04")
        _touch_archive("2026-12-05")
        _touch_archive("2026-10-01")
        assert _json()["archived_files_not_shown"] == 2

    def test_aware_since_with_non_utc_offset_compares_utc_date(
        self, tmp_config_dir: Path
    ) -> None:
        _touch_archive("2026-11-30")
        result = _run(
            "--since", "2026-12-01T00:00+14:00", "--until", "2026-12-05T00:00:00+00:00"
        )
        assert result.exit_code == 0, result.output
        assert "1 archived session files may hold in-window sessions" in result.stderr


class TestReadOnly:
    def test_state_file_bytes_unchanged(self, tmp_config_dir: Path) -> None:
        _seed_sessions(_sess("a", _make_usage(by_model={"m": _tot(1, 1)})))
        before = state_file().read_bytes()
        assert _run().exit_code == 0
        assert _run("--json", "--include-identifiers").exit_code == 0
        assert state_file().read_bytes() == before

    def test_does_not_take_sessions_lock(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_sessions(_sess("a", _make_usage(by_model={"m": _tot(1, 1)})))
        _touch_archive("2026-12-04")
        entered: list[str] = []

        def _forbidden(name: str) -> Callable[..., None]:
            def _fail(*_a: object, **_k: object) -> None:
                entered.append(name)
                pytest.fail(f"{name} must not be called by a read-only report")

            return _fail

        for target in (
            "cw.config.sessions_lock",
            "cw.session_retention.sessions_lock",
            "cw.config.mutate_state",
            "cw.config.save_state",
            "cw.session_retention.save_state",
        ):
            monkeypatch.setattr(target, _forbidden(target))

        result = _run()

        assert result.exit_code == 0, result.output
        assert entered == []
        assert "1 archived session files" in result.stderr

    def test_corrupt_state_surfaces_cwerror_exit_1(self, tmp_config_dir: Path) -> None:
        state_dir().mkdir(parents=True, exist_ok=True)
        state_file().write_text("{not json")
        result = _run()
        assert result.exit_code == 1
        assert "cannot read cw state" in result.output
        assert str(tmp_config_dir) not in result.output


_FLOW_WINDOW = (
    "--since",
    WINDOW_START.isoformat(),
    "--until",
    WINDOW_END.isoformat(),
)


def _seed_flow_state() -> None:
    usage = _make_usage(
        by_model={"m": _tot(100, 10, cached=40)},
        by_stage={
            UsageStage.PLAN: _tot(60, 6, cached=20, turns=2),
            UsageStage.PLAN_STATION: _tot(40, 4, cached=20, turns=3),
        },
    )
    _seed_sessions(
        flow_session(
            "flow-a",
            client="client-a",
            usage=usage,
            last_result=sentinel("stage_complete"),
        ),
        flow_session("flow-b", client="client-b", ticket="T-2", usage=usage),
        flow_session("flow-run", ticket="T-3", completed_at=None, usage=usage),
    )
    events_dir().mkdir(parents=True, exist_ok=True)
    (events_dir() / "inbox.jsonl").write_text(
        jsonl(
            [
                requeued(at=BEFORE_WINDOW),
                spawned("flow-a"),
                spawned("flow-b", "T-2", client="client-b"),
                spawned("flow-run", "T-3"),
                requeued(),
                requeued("T-2", client="client-b"),
            ]
        )
    )
    _archive(events_dir(), "2026-12-02", jsonl([resolution(), resolution()]))


class TestClientFilter:
    def test_client_filters_the_whole_report(self, tmp_config_dir: Path) -> None:
        _seed_sessions(
            _sess("a", _make_usage(by_model={"m": _tot(10, 1)}), client="client-a"),
            _sess("b", _make_usage(by_model={"m": _tot(20, 2)}), client="client-b"),
        )

        payload = _json("--client", "client-a")

        assert _obj(payload["sessions"])["in_window"] == 1
        assert _obj(payload["totals"])["input_tokens"] == 10
        assert "client-a" not in json.dumps(payload)


class TestFlow:
    def test_flow_end_to_end(self, tmp_config_dir: Path) -> None:
        _seed_flow_state()

        payload = _json("--flow", "--client", "client-a", *_FLOW_WINDOW)

        flow = _obj(payload["flow"])
        assert flow["events_covered"] is True
        totals = _obj(flow["totals"])
        # T-1 completed; T-3 is in flight and adds no usage. client-b is
        # filtered out of sessions and events alike.
        assert totals["tickets"] == 2
        assert totals["dispatches"] == 2
        assert totals["in_flight"] == 1
        assert totals["completed_sessions"] == 1
        assert totals["station_calls"] == 3
        assert totals["plan_revisions_proxy"] == 1
        assert totals["automated_requeues_proxy"] == 1
        assert totals["recorded_resolutions_proxy"] == 1
        assert totals["accepted_plans"] == 1
        assert _obj(flow["per_accepted_plan"])["planning"] == {
            "uncached_input_tokens": 60,
            "output_tokens": 10,
            "cached_input_tokens": 40,
        }
        assert _obj(flow["orchestrator"])["question_replies"] is None
        text = json.dumps(payload)
        assert "client-a" not in text
        assert "flow-a" not in text
        assert "T-1" not in text

    def test_flow_text_section(self, tmp_config_dir: Path) -> None:
        _seed_flow_state()

        result = _run("--flow", *_FLOW_WINDOW)

        assert result.exit_code == 0, result.output
        assert "Flow (" in result.stdout
        assert "  T02" in result.stdout

    def test_orchestrator_rollout_counts_without_the_path(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_flow_state()
        rollout = write_rollout(
            tmp_path / "rollout-private-name.jsonl",
            [
                rollout_meta(),
                rollout_user(IN_WINDOW, "u1", "kickoff"),
                rollout_reply(IN_WINDOW + timedelta(minutes=1), "u2"),
            ],
        )

        payload = _json("--flow", *_FLOW_WINDOW, "--orchestrator-rollout", str(rollout))

        orchestrator = _obj(_obj(payload["flow"])["orchestrator"])
        assert orchestrator["question_replies"] == 1
        assert orchestrator["kickoff_messages_excluded"] == 1
        assert "rollout-private-name" not in json.dumps(payload)

    def test_rollout_without_flow_is_a_usage_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = _run("--orchestrator-rollout", str(tmp_path / "r.jsonl"))

        assert result.exit_code == 2
        assert "--orchestrator-rollout needs --flow." in result.output

    def test_no_flow_reads_without_flow(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_flow_state()

        def _fail(*_a: object, **_k: object) -> None:
            pytest.fail("flow inputs must not be read without --flow")

        monkeypatch.setattr("cw.cli.usage_report.read_event_history", _fail)
        monkeypatch.setattr("cw.cli.usage_report.read_orchestrator_rollout", _fail)

        payload = _json(*_FLOW_WINDOW)

        assert "flow" not in payload

    def test_corrupt_event_archive_is_a_cwerror(self, tmp_config_dir: Path) -> None:
        _seed_flow_state()
        _archive(events_dir(), "2026-12-01", "{bad\n" + jsonl([requeued()]))

        result = _run("--flow", *_FLOW_WINDOW)

        assert result.exit_code == 1
        assert "cannot read cw state (JSONDecodeError)" in result.output


class TestFlowBaseline:
    def test_needs_flow(self, tmp_config_dir: Path) -> None:
        result = _run("--flow-baseline", "missing.json")
        assert result.exit_code == 2
        assert "--flow-baseline needs --flow." in result.output

    def test_bad_file(self, tmp_config_dir: Path) -> None:
        result = _run("--flow", "--flow-baseline", "secret-dir.json")
        assert result.exit_code == 1
        assert "flow baseline" in result.output
        assert "secret-dir" not in result.output

    def test_help_names_the_file_to_pass(self) -> None:
        command = main.get_command(click.Context(main), "usage-report")
        assert command is not None
        option = next(p for p in command.params if p.name == "flow_baseline")
        assert isinstance(option, click.Option)
        assert option.help == (
            "Compare with a saved baseline: the file written by --flow --json, or"
            " its flow object alone. Needs --flow."
        )

    def test_a_saved_report_loads_unedited(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_flow_state()
        saved = _run("--flow", "--json", *_FLOW_WINDOW)
        assert saved.exit_code == 0, saved.output
        path = tmp_path / "base.json"
        path.write_text(saved.stdout)

        flow = _obj(
            _json("--flow", "--flow-baseline", str(path), *_FLOW_WINDOW)["flow"]
        )

        comparison = _obj(flow["comparison"])
        assert comparison["baseline"] == {
            "schema_version": 2,
            "window": flow["window"],
        }
        accepted = _obj(_obj(comparison["figures"])["accepted_plans"])
        assert accepted["baseline"] == accepted["current"]

    def test_saved_baseline(self, tmp_config_dir: Path) -> None:
        _seed_flow_state()
        path = (
            Path(__file__).resolve().parents[1]
            / "docs"
            / "rfc-0024-m0-baseline-2026-12.json"
        )
        args = ("--flow", "--flow-baseline", str(path), *_FLOW_WINDOW)
        flow = _obj(_json(*args)["flow"])
        assert flow["schema_version"] == 2
        figures = _obj(_obj(flow["comparison"])["figures"])
        assert _obj(figures["accepted_plans"])["baseline"] == 8
        result = _run(*args)
        assert result.exit_code == 0
        assert "Comparison with baseline" in result.stdout
