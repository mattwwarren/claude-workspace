"""Tests for cw.cli.session_inspect commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from freezegun import freeze_time

from cw.cli import main
from cw.cli.session_inspect import (
    _SESSION_WAIT_EXIT_HARD_TIMEOUT,
    _SESSION_WAIT_EXIT_TIMED_OUT,
    _resolve_session,
)
from cw.config import load_state
from cw.models import (
    CompletionReason,
    LastResultSource,
    ReapReason,
    Session,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    Stage,
)
from cw.models.usage import (
    SessionUsage,
    TokenTotals,
    UsageStage,
    UsageState,
    UsageUnavailableReason,
)
from cw.session_retention import prune_sessions
from tests._shared.review_builders import _make_diff
from tests._shared.session_seeding import _make_daemon_session, _seed_sessions


def _make_session(
    tmp_path: Path,
    *,
    session_id: str = "abcd1234",
    name: str = "test-client/impl",
    client: str = "test-client",
    purpose: SessionPurpose = SessionPurpose.IMPL,
    status: SessionStatus = SessionStatus.ACTIVE,
    origin: SessionOrigin = SessionOrigin.USER,
    worktree_path: Path | None = None,
    branch: str | None = None,
    surface_ref: str | None = None,
    claude_session_id: str | None = None,
    last_result: dict[str, object] | None = None,
    cost_usd: float | None = None,
    started_at: datetime | None = None,
    **overrides: object,
) -> Session:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, object] = {
        "id": session_id,
        "name": name,
        "client": client,
        "purpose": purpose,
        "status": status,
        "origin": origin,
        "workspace_path": workspace,
        "worktree_path": worktree_path,
        "branch": branch,
        "surface_ref": surface_ref,
        "claude_session_id": claude_session_id,
        "last_result": last_result,
        "cost_usd": cost_usd,
        "started_at": started_at or datetime(2025, 6, 1, 12, 0, 0, tzinfo=UTC),
    }
    kwargs.update(overrides)
    return _make_daemon_session(**kwargs)


class TestSessionShow:
    def test_show_by_id_prefix_json(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        session = _make_session(tmp_path, session_id="abcd1234")
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert set(data.keys()) == set(Session.model_fields.keys())
        assert data["id"] == "abcd1234"
        assert data["client"] == "test-client"

    def test_show_by_claude_session_id_prefix(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path,
            session_id="sess0001",
            claude_session_id="uuid-1234-5678-abcd",
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "uuid-1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["id"] == "sess0001"
        assert data["claude_session_id"] == "uuid-1234-5678-abcd"

    def test_show_not_found_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "noexist", "--json"])
        assert result.exit_code != 0
        assert result.exit_code == 1

    @freeze_time("2025-06-01 14:00:00")
    def test_show_human_output_uses_relative_time(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path,
            started_at=datetime(2025, 6, 1, 12, 0, 0, tzinfo=UTC),
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234"])
        assert result.exit_code == 0
        assert "started_at: 2h ago" in result.output

    def test_show_last_result_none(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        session = _make_session(tmp_path, last_result=None)
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["last_result"] is None

    def test_show_worktree_path_serialized_as_str(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        wt = tmp_path / "worktrees" / "my-wt"
        wt.mkdir(parents=True)
        session = _make_session(tmp_path, worktree_path=wt)
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data["worktree_path"], str)
        assert data["worktree_path"] == str(wt)

    def test_show_json_field_drift_guard(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Guards against session_inspect's hand-listed dict silently dropping
        fields as Session grows (GitHub #1624)."""
        session = _make_session(tmp_path)
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        missing = set(Session.model_fields.keys()) - set(data.keys())
        assert not missing, f"session show --json is missing fields: {sorted(missing)}"

    def test_show_json_includes_previously_missing_fields(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path,
            stage=Stage.REVIEW,
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
            reap_reason=ReapReason.IDLE_STALL,
            parent_session_id="parent1",
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["stage"] == "review"
        assert data["last_result_source"] == "stop_hook_harvest"
        assert data["reap_reason"] == "idle_stall"
        assert data["parent_session_id"] == "parent1"

    def test_show_json_datetime_fields_use_z_suffix(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """model_dump(mode="json") emits an RFC3339 "Z" suffix instead of the
        prior hand-rolled .isoformat()'s "+00:00" — an intentional, disclosed
        breaking change for session show/list --json (GitHub #1624), matching
        PR #1620's precedent for TicketTask's created_at."""
        session = _make_session(
            tmp_path,
            started_at=datetime(2025, 6, 1, 12, 0, 0, tzinfo=UTC),
            completed_at=datetime(2025, 6, 1, 13, 0, 0, tzinfo=UTC),
            idle_at=datetime(2025, 6, 1, 12, 30, 0, tzinfo=UTC),
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        for field in ("started_at", "completed_at", "idle_at"):
            assert data[field].endswith("Z"), data[field]
            assert "+00:00" not in data[field], data[field]

    def test_show_json_enum_and_path_representations_unchanged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Regression lock: purpose/status/origin/completed_reason keep
        emitting the bare .value string under model_dump(mode="json") — same
        representation as the pre-#1624 hand-listed dict. worktree_path's
        str(...) representation is covered separately by
        test_show_worktree_path_serialized_as_str above."""
        session = _make_session(
            tmp_path,
            purpose=SessionPurpose.DEBT,
            status=SessionStatus.COMPLETED,
            origin=SessionOrigin.DAEMON,
            completed_reason=CompletionReason.NORMAL,
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["purpose"] == "debt"
        assert data["status"] == "completed"
        assert data["origin"] == "daemon"
        assert data["completed_reason"] == "normal"

    def test_show_human_output_surfaces_operator_relevant_fields(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """_print_session_human independently hand-lists fields (GitHub
        #1624) — guard that stage/last_result_source/reap_reason are
        rendered with their values, not just present as labels."""
        session = _make_session(
            tmp_path,
            stage=Stage.IMPL,
            last_result_source=LastResultSource.GIT_SYNTHESIS,
            reap_reason=ReapReason.WALL_CLOCK_BUDGET,
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "abcd1234"])
        assert result.exit_code == 0
        assert "stage: impl" in result.output
        assert "last_result_source: git_synthesis" in result.output
        assert "reap_reason: wall_clock_budget" in result.output


class TestSessionShowStartContext:
    """Start-context and per-model/subagent lines in ``session show`` (#4102)."""

    @staticmethod
    def _lines(tmp_path: Path, usage: SessionUsage | None) -> list[str]:
        _seed_sessions(_make_session(tmp_path, usage=usage))
        result = CliRunner().invoke(main, ["session", "show", "abcd1234"])
        assert result.exit_code == 0
        return result.output.splitlines()

    @staticmethod
    def _rich_usage() -> SessionUsage:
        return SessionUsage(
            state=UsageState.RECORDED,
            by_model={
                "a": TokenTotals(
                    input_tokens=100,
                    cached_input_tokens=40,
                    cache_write_input_tokens=7,
                    output_tokens=10,
                    reasoning_tokens=5,
                    turns=2,
                ),
                "b": TokenTotals(input_tokens=1, output_tokens=2, turns=1),
            },
            subagents={
                "m": TokenTotals(input_tokens=9, output_tokens=3, turns=1),
            },
            subagent_transcripts=2,
            start_context_tokens=41200,
        )

    def test_start_context_line(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        lines = self._lines(tmp_path, self._rich_usage())

        assert "start_context_tokens: 41200" in lines

    def test_usage_none_shows_none_and_no_breakdown(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        lines = self._lines(tmp_path, None)

        assert "start_context_tokens: None" in lines
        assert not any(line.startswith("usage_model") for line in lines)
        assert not any(line.startswith("usage_subagent") for line in lines)

    def test_model_and_subagent_breakdown_lines(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        lines = self._lines(tmp_path, self._rich_usage())

        assert (
            "usage_model a: input=100 cached=40 cache_write=7 output=10 "
            "reasoning=5 turns=2" in lines
        )
        assert (
            "usage_model b: input=1 cached=0 cache_write=0 output=2 "
            "reasoning=0 turns=1" in lines
        )
        assert (
            "usage_subagent m: input=9 cached=0 cache_write=0 output=3 "
            "reasoning=0 turns=1" in lines
        )
        assert "usage_subagent_transcripts: 2" in lines

    def test_subagent_transcripts_line_only_when_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        usage = self._rich_usage().model_copy(update={"subagent_transcripts": 0})

        lines = self._lines(tmp_path, usage)

        assert not any(line.startswith("usage_subagent_transcripts") for line in lines)

    def test_existing_usage_line_is_unchanged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        lines = self._lines(tmp_path, self._rich_usage())

        usage_lines = [line for line in lines if line.startswith("usage:")]
        assert len(usage_lines) == 1
        assert usage_lines[0].startswith(
            "usage: recorded input=101 cached=40 output=12 reasoning=5 total="
        )
        assert usage_lines[0].endswith(" turns=3")

    def test_json_carries_start_context_and_subagents(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_sessions(_make_session(tmp_path, usage=self._rich_usage()))

        result = CliRunner().invoke(main, ["session", "show", "abcd1234", "--json"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["usage"]["start_context_tokens"] == 41200
        assert data["usage"]["subagents"]["m"]["input_tokens"] == 9
        assert data["usage"]["subagent_transcripts"] == 2


class TestSessionShowUsage:
    """The ``usage:`` line and ``--json`` field (#3063)."""

    @staticmethod
    def _show(tmp_path: Path, usage: SessionUsage | None) -> str:
        _seed_sessions(_make_session(tmp_path, usage=usage))
        result = CliRunner().invoke(main, ["session", "show", "abcd1234"])
        assert result.exit_code == 0
        return next(
            line for line in result.output.splitlines() if line.startswith("usage:")
        )

    def test_none(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        assert self._show(tmp_path, None) == "usage: none"

    def test_recorded(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        usage = SessionUsage(
            state=UsageState.RECORDED,
            by_model={
                "a": TokenTotals(
                    input_tokens=100,
                    cached_input_tokens=40,
                    output_tokens=10,
                    reasoning_tokens=5,
                    turns=2,
                ),
                "b": TokenTotals(input_tokens=1, output_tokens=2, turns=1),
            },
        )

        assert self._show(tmp_path, usage) == (
            "usage: recorded input=101 cached=40 output=12 reasoning=5 "
            "total=113 turns=3"
        )

    def test_partial(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        usage = SessionUsage(
            state=UsageState.PARTIAL,
            by_model={"a": TokenTotals(input_tokens=7, output_tokens=3, turns=1)},
            unavailable_turns=1,
            unavailable_reason=UsageUnavailableReason.NO_OUTPUT,
        )

        assert self._show(tmp_path, usage).startswith(
            "usage: partial input=7 cached=0 output=3 reasoning=0 total=10 turns=1"
        )

    def test_unavailable_codex_turns(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        usage = SessionUsage(
            state=UsageState.UNAVAILABLE,
            unavailable_turns=2,
            unavailable_reason=UsageUnavailableReason.NO_USAGE_BLOCK,
        )

        assert self._show(tmp_path, usage) == (
            "usage: unavailable (reason=no_usage_block, turns=2)"
        )

    def test_unavailable_backend_marker_names_the_follow_up(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        usage = SessionUsage(
            state=UsageState.UNAVAILABLE,
            unavailable_reason=UsageUnavailableReason.BACKEND_OUTPUT_UNPINNED,
        )

        assert self._show(tmp_path, usage) == (
            "usage: unavailable (reason=backend_output_unpinned, turns=0): "
            "no pinned output shape for this backend; see #3552"
        )

    def test_unavailable_without_a_reason(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        usage = SessionUsage(state=UsageState.UNAVAILABLE)

        assert self._show(tmp_path, usage) == (
            "usage: unavailable (reason=unknown, turns=0)"
        )

    def test_json_carries_usage_with_enum_values_as_strings(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        usage = SessionUsage(
            state=UsageState.RECORDED,
            by_stage={UsageStage.FIX: TokenTotals(input_tokens=1, turns=1)},
            by_model={"m": TokenTotals(input_tokens=1, turns=1)},
        )
        _seed_sessions(_make_session(tmp_path, usage=usage))

        result = CliRunner().invoke(main, ["session", "show", "abcd1234", "--json"])

        data = json.loads(result.output)
        assert data["usage"]["state"] == "recorded"
        assert list(data["usage"]["by_stage"]) == ["fix"]


class TestSessionList:
    def test_list_excludes_completed_by_default(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        active = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.ACTIVE
        )
        completed = _make_session(
            tmp_path, session_id="sess0002", status=SessionStatus.COMPLETED
        )
        _seed_sessions(active)
        _seed_sessions(completed)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--json"])
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" in ids
        assert "sess0002" not in ids

    def test_list_excludes_timed_out_by_default(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        active = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.ACTIVE
        )
        timed_out = _make_session(
            tmp_path, session_id="sess0002", status=SessionStatus.TIMED_OUT
        )
        _seed_sessions(active)
        _seed_sessions(timed_out)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--json"])
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" in ids
        assert "sess0002" not in ids

    def test_list_includes_completed_when_status_filter(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        active = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.ACTIVE
        )
        completed = _make_session(
            tmp_path, session_id="sess0002", status=SessionStatus.COMPLETED
        )
        _seed_sessions(active)
        _seed_sessions(completed)
        runner = CliRunner()
        result = runner.invoke(
            main, ["session", "list", "--status", "completed", "--json"]
        )
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" not in ids
        assert "sess0002" in ids

    def test_list_filter_by_client(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        s1 = _make_session(tmp_path, session_id="sess0001", client="foo-client")
        s2 = _make_session(tmp_path, session_id="sess0002", client="bar-client")
        _seed_sessions(s1)
        _seed_sessions(s2)
        runner = CliRunner()
        result = runner.invoke(
            main, ["session", "list", "--client", "foo-client", "--json"]
        )
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" in ids
        assert "sess0002" not in ids

    def test_list_filter_by_purpose(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        impl = _make_session(
            tmp_path, session_id="sess0001", purpose=SessionPurpose.IMPL, name="c/impl"
        )
        idea = _make_session(
            tmp_path, session_id="sess0002", purpose=SessionPurpose.IDEA, name="c/idea"
        )
        _seed_sessions(impl)
        _seed_sessions(idea)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--purpose", "impl", "--json"])
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" in ids
        assert "sess0002" not in ids

    def test_list_filter_by_review_purpose(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#3253: a codex REVIEW session filters, lists and shows as ``review``."""
        review = _make_session(
            tmp_path,
            session_id="sess0001",
            purpose=SessionPurpose.REVIEW,
            # Name avoids "review" so the list assertion sees the purpose column.
            name="c/stage-1",
        )
        impl = _make_session(
            tmp_path, session_id="sess0002", purpose=SessionPurpose.IMPL, name="c/impl"
        )
        _seed_sessions(review, impl)
        runner = CliRunner()
        result = runner.invoke(
            main, ["session", "list", "--purpose", "review", "--json"]
        )
        assert result.exit_code == 0, result.output
        assert [s["id"] for s in json.loads(result.output)] == ["sess0001"]

        human = runner.invoke(main, ["session", "list", "--purpose", "review"])
        assert human.exit_code == 0, human.output
        assert "review" in human.output
        assert "sess0002" not in human.output

        shown = runner.invoke(main, ["session", "show", "sess0001"])
        assert shown.exit_code == 0, shown.output
        assert "purpose: review" in shown.output

    def test_list_filter_by_ticket(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        # ticket_id_for_session parses "client/auto-dev/238" -> "238"
        auto_dev = _make_session(
            tmp_path,
            session_id="sess0001",
            name="claude-workspace/auto-dev/238",
            client="claude-workspace",
        )
        other = _make_session(
            tmp_path,
            session_id="sess0002",
            name="claude-workspace/auto-dev/999",
            client="claude-workspace",
        )
        _seed_sessions(auto_dev)
        _seed_sessions(other)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--ticket", "238", "--json"])
        assert result.exit_code == 0
        sessions = json.loads(result.output)
        ids = {s["id"] for s in sessions}
        assert "sess0001" in ids
        assert "sess0002" not in ids

    def test_list_json_is_array(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        s1 = _make_session(tmp_path, session_id="sess0001")
        _seed_sessions(s1)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert len(data) == 1
        assert set(data[0].keys()) == set(Session.model_fields.keys())

    def test_list_json_field_drift_guard(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Guards against session_inspect's hand-listed dict silently
        dropping fields as Session grows (GitHub #1624)."""
        session = _make_session(tmp_path)
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        missing = set(Session.model_fields.keys()) - set(data[0].keys())
        assert not missing, f"session list --json is missing fields: {sorted(missing)}"

    def test_list_human_output_shows_headers(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_sessions(_make_session(tmp_path))
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list"])
        assert result.exit_code == 0
        assert "CLIENT" in result.output
        assert "STATUS" in result.output
        assert "ID" in result.output


class TestSessionWait:
    def test_wait_exits_0_when_already_completed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.COMPLETED
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "wait", "sess0001"])
        assert result.exit_code == 0

    def test_wait_exits_1_when_already_timed_out(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.TIMED_OUT
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "wait", "sess0001"])
        assert result.exit_code == _SESSION_WAIT_EXIT_TIMED_OUT

    def test_wait_timeout_exits_124(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ACTIVE session — will never reach the --until set within the tiny timeout.
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.ACTIVE
        )
        _seed_sessions(session)
        monkeypatch.setattr("cw.cli.session_inspect._WAIT_POLL_INTERVAL", 0)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "wait", "sess0001", "--timeout", "-1"])
        assert result.exit_code == _SESSION_WAIT_EXIT_HARD_TIMEOUT

    def test_wait_json_output_schema(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.COMPLETED
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "wait", "sess0001", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert "session_id" in data
        assert "status" in data
        assert "elapsed_seconds" in data
        assert isinstance(data["elapsed_seconds"], float)

    def test_wait_custom_until_set(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        # --until timed_out: when status is TIMED_OUT, exit 1 per operator resolution
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.TIMED_OUT
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(
            main, ["session", "wait", "sess0001", "--until", "timed_out"]
        )
        assert result.exit_code == _SESSION_WAIT_EXIT_TIMED_OUT

    def test_wait_human_output_prints_status(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(
            tmp_path, session_id="sess0001", status=SessionStatus.COMPLETED
        )
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "wait", "sess0001"])
        assert result.exit_code == 0
        assert "completed" in result.output


class TestSessionResult:
    def test_result_prints_last_result_json(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(tmp_path, last_result={"status": "shipped", "pr": 42})
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "result", "abcd1234"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "shipped"
        assert data["pr"] == 42

    def test_result_surfaces_diagnostics_path_in_blocker_details(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A CODEX_REVIEW_UNPARSEABLE blocked last_result carries the diagnostics
        bundle path in blocker.details, which `session result` prints (#1239)."""
        from cw.codex_review import synthesize_codex_review_result
        from cw.executor_diagnostics import render_bundle_path
        from cw.models import Stage, TicketTask
        from cw.review_findings import ReviewerRunFailure

        result, _verdict = synthesize_codex_review_result(
            task=TicketTask(ticket_id="T-1", client="c", stage=Stage.REVIEW),
            worktree=tmp_path,
            documents=[],
            failures=[ReviewerRunFailure(role="Code Quality Reviewer", reason="crash")],
            diff=_make_diff(),
            reviewed_sha="sha",
            session_id="abcd1234",
            default_branch="main",
            fix_loop_enabled=False,
        )
        session = _make_session(tmp_path, last_result=result.model_dump(mode="json"))
        _seed_sessions(session)
        runner = CliRunner()
        cli_result = runner.invoke(main, ["session", "result", "abcd1234"])
        assert cli_result.exit_code == 0
        data = json.loads(cli_result.output)
        # Pointer is built via the same render_bundle_path the code under
        # test calls, so the assertion is correct under either rendering
        # branch.
        bundle = render_bundle_path("abcd1234")
        assert (
            data["blocker"]["details"]
            == f"Code Quality Reviewer (crash) [diagnostics: {bundle}]"
        )

    def test_result_none_exits_1_with_stderr(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = _make_session(tmp_path, last_result=None)
        _seed_sessions(session)
        runner = CliRunner()
        result = runner.invoke(main, ["session", "result", "abcd1234"])
        assert result.exit_code == 1
        assert "No result recorded" in result.output

    def test_result_not_found_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["session", "result", "noexist"])
        assert result.exit_code != 0


_FIELD_RESULT: dict[str, object] = {
    "status": "shipped",
    "pr": 42,
    "blocker": {"reason": "x_foo", "details": "d"},
    "commits": [{"sha": "abc123"}, {"sha": "def456"}],
}


class TestSessionResultFields:
    """``session result --json`` / ``--field PATH`` (#2690)."""

    def _invoke(self, tmp_path: Path, *args: str) -> Result:
        _seed_sessions(_make_session(tmp_path, last_result=_FIELD_RESULT))
        return CliRunner().invoke(main, ["session", "result", "abcd1234", *args])

    def test_json_flag_is_a_no_op(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        _seed_sessions(_make_session(tmp_path, last_result=_FIELD_RESULT))
        runner = CliRunner()
        plain = runner.invoke(main, ["session", "result", "abcd1234"])
        flagged = runner.invoke(main, ["session", "result", "abcd1234", "--json"])
        assert flagged.exit_code == 0
        assert flagged.output == plain.output

    def test_string_field_prints_bare_value(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "status")
        assert result.exit_code == 0
        assert result.output == "shipped\n"

    def test_dotted_field_walks_nested_dicts(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "blocker.reason")
        assert result.output == "x_foo\n"

    def test_int_field_prints_json_scalar(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "pr")
        assert result.output == "42\n"

    def test_dict_field_prints_indented_json(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "blocker")
        assert result.output == json.dumps(_FIELD_RESULT["blocker"], indent=2) + "\n"

    def test_numeric_segment_indexes_a_list(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "commits.1.sha")
        assert result.exit_code == 0
        assert result.output == "def456\n"

    def test_repeated_field_prints_object_keyed_by_path_in_order(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(
            tmp_path, "--field", "status", "--field", "blocker.reason"
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert list(data) == ["status", "blocker.reason"]
        assert data == {"status": "shipped", "blocker.reason": "x_foo"}

    @pytest.mark.parametrize(
        "path", ["nope", "blocker.nope", "commits.9.sha", "commits.x", "status.x"]
    )
    def test_missing_path_exits_1_naming_the_path(
        self, tmp_config_dir: Path, tmp_path: Path, path: str
    ) -> None:
        result = self._invoke(tmp_path, "--field", path)
        assert result.exit_code == 1
        assert result.stdout == ""
        assert f"Field not found: {path}" in result.stderr

    def test_one_missing_among_several_exits_1(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        result = self._invoke(tmp_path, "--field", "status", "--field", "nope")
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "nope" in result.stderr

    def test_field_with_no_result_keeps_no_result_message(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_sessions(_make_session(tmp_path, last_result=None))
        result = CliRunner().invoke(
            main, ["session", "result", "abcd1234", "--field", "status"]
        )
        assert result.exit_code == 1
        assert "No result recorded" in result.output


# ---------------------------------------------------------------------------
# #1983: archive-aware session resolution + session list archive notice
# ---------------------------------------------------------------------------


def _seed_and_archive(
    tmp_path: Path,
    *,
    session_id: str,
    prune_at: datetime,
) -> None:
    """Seed one very old COMPLETED session and prune it into a dated archive."""
    session = _make_session(
        tmp_path,
        session_id=session_id,
        name=f"client-a/auto-dev/T-{session_id}",
        status=SessionStatus.COMPLETED,
        started_at=prune_at - timedelta(days=400),
        completed_at=prune_at - timedelta(days=400),
    )
    _seed_sessions(session)
    with freeze_time(prune_at):
        prune_sessions()


class TestResolveSessionArchiveFallback:
    def test_resolve_session_falls_back_to_archive_on_hot_miss(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        assert load_state().sessions == []

        found = _resolve_session("arc00001")
        assert found is not None
        assert found.id == "arc00001"

    def test_resolve_session_scans_newest_archive_first_stops_on_hit(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        _seed_and_archive(
            tmp_path,
            session_id="arc00002",
            prune_at=datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC),
        )

        found = _resolve_session("arc")
        assert found is not None
        assert found.id == "arc00002"

    def test_resolve_session_returns_none_when_absent_in_hot_and_archives(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        assert _resolve_session("zzzzzzzz") is None

    def test_session_show_resolves_an_archived_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["session", "show", "arc00001", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["id"] == "arc00001"


class TestSessionListArchiveNotice:
    def test_session_list_status_completed_prints_notice_when_archives_exist(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--status", "completed"])
        assert result.exit_code == 0, result.output
        assert "archived session file" in result.output

    def test_session_list_status_completed_no_notice_when_no_archives(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_sessions(_make_session(tmp_path, status=SessionStatus.COMPLETED))
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list", "--status", "completed"])
        assert result.exit_code == 0, result.output
        assert "archived session file" not in result.output

    def test_session_list_default_status_never_prints_notice(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_and_archive(
            tmp_path,
            session_id="arc00001",
            prune_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["session", "list"])
        assert result.exit_code == 0, result.output
        assert "archived session file" not in result.output
