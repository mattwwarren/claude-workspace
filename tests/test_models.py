"""Tests for cw.models - Pydantic models and state queries."""

from __future__ import annotations

import itertools
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest
import yaml
from pydantic import ValidationError

from cw.models import (
    DEFAULT_AUTO_PURPOSES,
    DEFAULT_LANE,
    DEV_QUEUE_SCHEMA_VERSION,
    MUST_FIX_OVERRIDE_KEY,
    TERMINAL_QUEUE_STATUSES,
    ClientConfig,
    CompletionReason,
    CwState,
    DevQueueStore,
    LaneConfig,
    LastResultSource,
    LaunchedFixWorker,
    MustFixOverride,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    PendingFixDispatch,
    PrState,
    QueueItemStatus,
    ReapPolicy,
    ReapReason,
    ReasoningEffort,
    SandboxMode,
    Session,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
    TicketTask,
    WatchedPr,
    WorkerEffort,
    counts_toward_client_ceiling,
)
from cw.models.bindings import Harness
from cw.models.client import TrackerMcpGateConfig
from cw.models.gate_block import GateBlockBackoff
from cw.models.operator_constraint import (
    PLAN_ACTOR,
    OperatorConstraint,
    render_constraint_entries,
    render_decided_entries,
    split_constraints,
)
from cw.models.operator_resolution import OPERATOR_RESOLUTIONS_KEY, OperatorResolution
from cw.models.orchestrator_config.stage import ModelPrice
from cw.review_finding_dispositions import FindingDisposition
from tests._shared.review_builders import _make_constraint
from tests._shared.session_seeding import _make_daemon_session
from tests._shared.workflow_text import yaml_fence_containing


@pytest.fixture(autouse=True)
def _reset_retired_review_key_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no retired-key warning issued (#2979).

    The warning fires once per process, so without this the first test to load
    a retired key would decide whether a later one sees the warning.
    """
    monkeypatch.setattr("cw.models.client._WARNED_RETIRED_REVIEW_KEYS", set())
    monkeypatch.setattr(
        "cw.models.orchestrator_config.stage._WARNED_RETIRED_STAGE_KEYS", set()
    )


class TestSessionPurpose:
    def test_enum_values(self) -> None:
        assert SessionPurpose.IMPL.value == "impl"
        assert SessionPurpose.IDEA.value == "idea"
        assert SessionPurpose.DEBT.value == "debt"

    def test_all_values(self) -> None:
        assert len(SessionPurpose) == 8
        assert SessionPurpose.PLAN.value == "plan"
        assert SessionPurpose.REVIEW.value == "review"
        assert SessionPurpose.FINALIZE.value == "finalize"


class TestSessionStatus:
    def test_enum_values(self) -> None:
        assert SessionStatus.ACTIVE.value == "active"
        assert SessionStatus.IDLE.value == "idle"
        assert SessionStatus.BACKGROUNDED.value == "backgrounded"
        assert SessionStatus.COMPLETED.value == "completed"
        assert SessionStatus.TIMED_OUT.value == "timed_out"

    def test_all_values(self) -> None:
        assert len(SessionStatus) == 5


class TestSession:
    def test_auto_id_generation(self, tmp_path: object) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert len(s.id) == 8
        assert re.match(r"^[0-9a-f]{8}$", s.id)

    def test_auto_id_is_unique(self) -> None:
        ids = {
            Session(
                name="c/impl",
                client="c",
                purpose=SessionPurpose.IMPL,
                workspace_path=Path("/dev/null"),
            ).id
            for _ in range(10)
        }
        assert len(ids) == 10

    def test_default_status_is_active(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.status == SessionStatus.ACTIVE

    def test_started_at_defaults_to_utc(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.started_at.tzinfo is not None
        assert s.started_at.tzinfo == UTC

    def test_optional_fields_default_none(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.worktree_path is None
        assert s.branch is None
        assert s.surface_ref is None
        assert s.claude_session_id is None
        assert s.backgrounded_at is None
        assert s.resumed_at is None
        assert s.completed_reason is None
        assert s.completed_at is None

    def test_permission_wait_latch_defaults_to_none(self) -> None:
        """#3957: pre-upgrade persisted state has no latch key and loads None."""
        raw = {
            "name": "c/impl",
            "client": "c",
            "purpose": "impl",
            "workspace_path": "/dev/null",
        }
        s = Session.model_validate(raw)
        assert s.permission_wait_paged_needs is None

    def test_legacy_last_handoff_path_ignored_on_load(self) -> None:
        raw = {
            "name": "c/impl",
            "client": "c",
            "purpose": "impl",
            "workspace_path": "/dev/null",
            "last_handoff_path": "/some/old/path/session.md",
        }
        s = Session.model_validate(raw)
        assert not hasattr(s, "last_handoff_path")

    def test_claude_session_id_round_trip(self) -> None:
        s = Session(
            id="abcd1234",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
            claude_session_id="550e8400-e29b-41d4-a716-446655440000",
        )
        json_str = s.model_dump_json()
        restored = Session.model_validate_json(json_str)
        assert restored.claude_session_id == "550e8400-e29b-41d4-a716-446655440000"

    def test_json_round_trip(self) -> None:
        s = Session(
            id="abcd1234",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.BACKGROUNDED,
            workspace_path=Path("/dev/null"),
            started_at=datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC),
            backgrounded_at=datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC),
        )
        json_str = s.model_dump_json()
        restored = Session.model_validate_json(json_str)
        assert restored.id == s.id
        assert restored.name == s.name
        assert restored.status == s.status
        assert restored.started_at == s.started_at
        assert restored.backgrounded_at == s.backgrounded_at

    def test_explicit_id_preserved(self) -> None:
        s = Session(
            id="custom99",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.id == "custom99"


class TestClientConfig:
    def test_defaults(self, tmp_path: object) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.default_branch == "main"
        assert c.worktree_base is None

    def test_custom_branch(self) -> None:
        c = ClientConfig(
            name="test", workspace_path=Path("/dev/null"), default_branch="develop"
        )
        assert c.default_branch == "develop"

    def test_feature_branch_prefix_default(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.feature_branch_prefix == "dev"

    def test_feature_branch_prefix_custom(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            feature_branch_prefix="feat",
        )
        assert c.feature_branch_prefix == "feat"

    def test_default_auto_purposes(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.auto_purposes == [
            SessionPurpose.IDEA,
            SessionPurpose.IMPL,
            SessionPurpose.DEBT,
        ]

    def test_custom_auto_purposes(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            auto_purposes=[SessionPurpose.IMPL, SessionPurpose.IDEA],
        )
        assert len(c.auto_purposes) == 2
        assert SessionPurpose.DEBT not in c.auto_purposes

    def test_auto_purposes_instances_are_independent(self) -> None:
        c1 = ClientConfig(name="a", workspace_path=Path("/dev/null"))
        c2 = ClientConfig(name="b", workspace_path=Path("/dev/null"))
        c1.auto_purposes.append(SessionPurpose.IMPL)
        assert len(c2.auto_purposes) == len(DEFAULT_AUTO_PURPOSES)

    def test_default_purpose_prompts(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.purpose_prompts == {}

    def test_custom_purpose_prompts(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            purpose_prompts={"idea": "Focus on HIPAA compliance."},
        )
        assert c.purpose_prompts["idea"] == "Focus on HIPAA compliance."

    def test_worktree_mode_valid(self) -> None:
        c = ClientConfig(
            name="test",
            repo_path=Path("/home/user/repo"),
            branch="client-a",
        )
        assert c.is_worktree_client is True
        # workspace_path auto-set to repo_path as sentinel
        assert c.workspace_path == c.repo_path

    def test_legacy_mode_not_worktree(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.is_worktree_client is False
        assert c.repo_path is None
        assert c.branch is None

    def test_missing_both_raises(self) -> None:
        with pytest.raises(ValueError, match="workspace_path or both"):
            ClientConfig(name="test")

    def test_repo_path_without_branch_raises(self) -> None:
        with pytest.raises(ValueError, match="workspace_path or both"):
            ClientConfig(name="test", repo_path=Path("/home/user/repo"))

    def test_branch_without_repo_path_raises(self) -> None:
        with pytest.raises(ValueError, match="workspace_path or both"):
            ClientConfig(name="test", branch="client-a")

    def test_explicit_workspace_overrides_sentinel(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/explicit/path"),
            repo_path=Path("/home/user/repo"),
            branch="client-a",
        )
        assert c.is_worktree_client is True
        # Explicit workspace_path is preserved
        assert c.workspace_path == Path("/explicit/path")

    def test_worker_model_defaults_to_none(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.worker_model is None

    def test_worker_effort_defaults_to_none(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.worker_effort is None

    @pytest.mark.parametrize("level", list(WorkerEffort), ids=lambda m: m.value)
    def test_worker_effort_accepts_every_member_and_round_trips(
        self, level: WorkerEffort
    ) -> None:
        c = ClientConfig(
            name="test", workspace_path=Path("/dev/null"), worker_effort=level
        )
        assert c.worker_effort is level
        dumped = c.model_dump(mode="json")
        assert dumped["worker_effort"] == level.value
        assert ClientConfig(**dumped).worker_effort is level

    def test_worker_effort_rejects_unknown_level(self) -> None:
        with pytest.raises(ValidationError):
            ClientConfig.model_validate(
                {
                    "name": "test",
                    "workspace_path": "/dev/null",
                    "worker_effort": "turbo",
                }
            )

    def test_worker_model_accepts_opaque_string(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            worker_model="claude-sonnet-4-6-20251015",
        )
        assert c.worker_model == "claude-sonnet-4-6-20251015"

    def test_worker_model_round_trip(self) -> None:
        original = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            worker_model="claude-haiku-4-5-20251001",
        )
        data = original.model_dump(mode="json")
        restored = ClientConfig.model_validate(data)
        assert restored.worker_model == "claude-haiku-4-5-20251001"

    def test_quality_gate_commands_defaults_to_none(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.quality_gate_commands is None

    def test_quality_gate_commands_accepts_opaque_string(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            quality_gate_commands="npm run lint",
        )
        assert c.quality_gate_commands == "npm run lint"

    def test_quality_gate_commands_accepts_empty_string(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            quality_gate_commands="",
        )
        assert c.quality_gate_commands == ""

    def test_merge_gate_ignore_paths_defaults_to_empty_list(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.merge_gate_ignore_paths == []

    def test_merge_gate_ignore_paths_accepts_list(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            merge_gate_ignore_paths=["mypy-baseline.txt", "uv.lock"],
        )
        assert c.merge_gate_ignore_paths == ["mypy-baseline.txt", "uv.lock"]

    def test_merge_gate_ignore_paths_round_trip(self) -> None:
        original = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            merge_gate_ignore_paths=["mypy-baseline.txt"],
        )
        data = original.model_dump(mode="json")
        restored = ClientConfig.model_validate(data)
        assert restored.merge_gate_ignore_paths == ["mypy-baseline.txt"]

    def test_merge_gate_enabled_defaults_to_true(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.merge_gate_enabled is True

    @pytest.mark.parametrize("value", [True, False])
    def test_merge_gate_enabled_round_trip(self, value: bool) -> None:
        original = ClientConfig(
            name="test", workspace_path=Path("/dev/null"), merge_gate_enabled=value
        )
        restored = ClientConfig.model_validate(original.model_dump(mode="json"))
        assert restored.merge_gate_enabled is value

    @pytest.mark.parametrize("value", ["no", "false", "yes", 0, 1, None, []])
    def test_merge_gate_enabled_rejects_non_bool(self, value: object) -> None:
        with pytest.raises(ValidationError):
            ClientConfig.model_validate(
                {
                    "name": "test",
                    "workspace_path": "/dev/null",
                    "merge_gate_enabled": value,
                }
            )

    def test_occupancy_gate_enabled_defaults_to_inherit(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.occupancy_gate_enabled is None

    def test_blocked_result_requeue_defaults_to_opt_in(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.blocked_result_requeue_enabled is False

    def test_occupancy_gate_enabled_accepts_false_override(self) -> None:
        c = ClientConfig(
            name="test",
            workspace_path=Path("/dev/null"),
            occupancy_gate_enabled=False,
        )
        assert c.occupancy_gate_enabled is False

    def test_tracker_mcp_gate_defaults_to_none(self) -> None:
        """#2442: omitted from clients.yaml -> the gate never runs."""
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.bindings.tickets is None

    @pytest.mark.parametrize(
        ("gate", "backend", "expected"),
        [
            (None, "codex", None),
            (TrackerMcpGateConfig(plugin_id="linear@acme"), "codex", None),
            (TrackerMcpGateConfig(servers={"codex": "linear"}), "codex", "linear"),
            (TrackerMcpGateConfig(servers={"codex": "linear"}), "opencode", None),
        ],
    )
    def test_tracker_mcp_server_lookup(
        self, gate: TrackerMcpGateConfig | None, backend: str, expected: str | None
    ) -> None:
        """#3309: one lookup for every site that reads a backend's MCP server."""
        c = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": Path("/dev/null"),
                "tracker_mcp_gate": gate,
            }
        )
        assert c.tracker_mcp_server(backend) == expected

    def test_tracker_mcp_gate_config_defaults(self) -> None:
        from cw.models.client import TrackerMcpGateConfig

        gate = TrackerMcpGateConfig(plugin_id="linear@acme")
        assert gate.enabled is False
        assert gate.settings_path == ".claude/settings.json"

    def test_tracker_mcp_gate_config_requires_plugin_id_or_servers(self) -> None:
        from cw.models.client import TrackerMcpGateConfig

        with pytest.raises(ValidationError, match="plugin_id or servers"):
            TrackerMcpGateConfig.model_validate({"enabled": True})

    def test_tracker_mcp_gate_config_rejects_empty_servers_alone(self) -> None:
        from cw.models.client import TrackerMcpGateConfig

        with pytest.raises(ValidationError, match="plugin_id or servers"):
            TrackerMcpGateConfig.model_validate({"enabled": True, "servers": {}})

    def test_tracker_mcp_gate_config_servers_only_is_valid(self) -> None:
        """#3055: a servers-only gate needs no plugin_id."""
        from cw.models.client import TrackerMcpGateConfig

        gate = TrackerMcpGateConfig.model_validate(
            {"enabled": True, "servers": {"opencode": "linear", "codex": "linear"}}
        )
        assert gate.plugin_id is None
        assert gate.servers == {"opencode": "linear", "codex": "linear"}

    def test_tracker_mcp_gate_config_plugin_only_still_valid(self) -> None:
        from cw.models.client import TrackerMcpGateConfig

        gate = TrackerMcpGateConfig.model_validate({"plugin_id": "linear@acme"})
        assert gate.plugin_id == "linear@acme"
        assert gate.servers is None

    @pytest.mark.parametrize("backend", ["claude-native", "local", "bogus"])
    def test_tracker_mcp_gate_config_rejects_unknown_server_backend(
        self, backend: str
    ) -> None:
        from cw.models.client import TrackerMcpGateConfig

        with pytest.raises(ValidationError, match="servers key"):
            TrackerMcpGateConfig.model_validate({"servers": {backend: "linear"}})

    @pytest.mark.parametrize("value", ["", "   "])
    def test_tracker_mcp_gate_config_rejects_blank_server(self, value: str) -> None:
        from cw.models.client import TrackerMcpGateConfig

        with pytest.raises(ValidationError, match="blank"):
            TrackerMcpGateConfig.model_validate({"servers": {"opencode": value}})

    def test_tracker_mcp_gate_config_rejects_unknown_key(self) -> None:
        from cw.models.client import TrackerMcpGateConfig

        with pytest.raises(ValidationError):
            TrackerMcpGateConfig.model_validate(
                {"plugin_id": "linear@acme", "bogus": 1}
            )

    def test_tracker_mcp_gate_round_trip(self) -> None:
        original = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "tracker_mcp_gate": {"enabled": True, "plugin_id": "linear@acme"},
            }
        )
        data = original.model_dump(mode="json")
        restored = ClientConfig.model_validate(data)
        tickets = restored.bindings.tickets
        assert tickets is not None
        assert tickets.mcp is not None
        assert tickets.mcp[Harness.CLAUDE_NATIVE].plugin_id == "linear@acme"
        assert tickets.preflight.enabled is True
        assert tickets.preflight.settings_path == ".claude/settings.json"

    def test_review_config_defaults(self) -> None:
        """#2787: omitted -> blocking mode, no ceiling or backend override."""
        from cw.models.client import ReviewConfig

        review = ReviewConfig()
        assert review.convergence == "blocking"
        assert review.max_cycles is None
        assert review.confirm_backend is None
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.review == ReviewConfig()

    @pytest.mark.parametrize("bad", [0, -1])
    def test_review_config_max_cycles_must_be_positive(self, bad: int) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig(max_cycles=bad)

    def test_review_config_rejects_unknown_key(self) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"bogus": 1})

    @pytest.mark.parametrize(
        "payload",
        [{"convergence": "strict"}, {"confirm_backend": "gemini"}],
    )
    def test_review_config_rejects_unknown_literals(
        self, payload: dict[str, str]
    ) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate(payload)

    @pytest.mark.parametrize("backend", ["codex", "claude", "none"])
    def test_review_config_accepts_confirm_backends(self, backend: str) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate({"confirm_backend": backend})
        assert review.confirm_backend == backend

    def test_review_config_effective_max_cycles(self) -> None:
        from cw.models.client import (
            DEFAULT_BLOCKING_MAX_CYCLES,
            DEFAULT_CLEAN_MAX_CYCLES,
            ReviewConfig,
        )

        assert DEFAULT_BLOCKING_MAX_CYCLES == 5
        assert DEFAULT_CLEAN_MAX_CYCLES == 8
        assert ReviewConfig().effective_max_cycles == 5
        assert ReviewConfig(convergence="clean").effective_max_cycles == 8
        assert ReviewConfig(max_cycles=3).effective_max_cycles == 3
        assert (
            ReviewConfig(convergence="clean", max_cycles=12).effective_max_cycles == 12
        )

    def test_review_config_is_clean_reads_convergence_only(self) -> None:
        """``is_clean`` is the one clean-mode predicate (#2817)."""
        from cw.models.client import ReviewConfig

        assert ReviewConfig().is_clean is False
        assert ReviewConfig(convergence="blocking").is_clean is False
        assert ReviewConfig(convergence="clean").is_clean is True
        assert (
            ReviewConfig(
                max_cycles=3, confirm_backend="claude", default_merge_tolerance=False
            ).is_clean
            is False
        )
        assert (
            ReviewConfig(
                convergence="clean", max_cycles=3, confirm_backend="none"
            ).is_clean
            is True
        )

    def test_review_config_is_clean_is_not_serialized(self) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig(convergence="clean")
        assert "is_clean" not in review.model_dump()
        assert "is_clean" not in review.to_context()

    def test_review_config_to_context_blocking_ignores_max_cycles(self) -> None:
        """Blocking mode: the configured max_cycles is inert -> null."""
        from cw.models.client import ReviewConfig

        assert ReviewConfig().to_context() == {
            "convergence": "blocking",
            "max_cycles": None,
            "confirm_backend": None,
            "default_merge_tolerance": True,
            "engine": None,
        }
        assert ReviewConfig(max_cycles=3).to_context()["max_cycles"] is None

    def test_review_config_to_context_clean_resolves_ceiling(self) -> None:
        from cw.models.client import ReviewConfig

        assert ReviewConfig(convergence="clean").to_context() == {
            "convergence": "clean",
            "max_cycles": 8,
            "confirm_backend": None,
            "default_merge_tolerance": True,
            "engine": None,
        }
        assert ReviewConfig(
            convergence="clean", max_cycles=4, confirm_backend="none"
        ).to_context() == {
            "convergence": "clean",
            "max_cycles": 4,
            "confirm_backend": "none",
            "default_merge_tolerance": True,
            "engine": None,
        }

    def test_review_round_trip_from_yaml_shape(self) -> None:
        original = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "review": {
                    "convergence": "clean",
                    "max_cycles": 6,
                    "confirm_backend": "claude",
                },
            }
        )
        restored = ClientConfig.model_validate(original.model_dump(mode="json"))
        assert restored.review.convergence == "clean"
        assert restored.review.max_cycles == 6
        assert restored.review.confirm_backend == "claude"

    def test_review_omitted_leaves_dump_default(self) -> None:
        """Omitting ``review`` yields the all-default block in the dump."""
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.model_dump(mode="json")["review"] == {
            "convergence": "blocking",
            "max_cycles": None,
            "confirm_backend": None,
            "default_merge_tolerance": True,
            "confirm_reentry": True,
            "engine": None,
            "attestation": None,
            "debt_autoenqueue": None,
            "tolerated_worktree_paths": [],
        }

    def test_confirm_reentry_defaults_true(self) -> None:
        """#2807: the confirm-feedback re-entry is on by default."""
        from cw.models.client import ReviewConfig

        assert ReviewConfig().confirm_reentry is True
        assert ReviewConfig(convergence="clean").confirm_reentry is True

    def test_confirm_reentry_round_trips_false_from_yaml_shape(self) -> None:
        original = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "review": {"convergence": "clean", "confirm_reentry": False},
            }
        )
        restored = ClientConfig.model_validate(original.model_dump(mode="json"))
        assert restored.review.confirm_reentry is False

    def test_confirm_reentry_rejects_a_non_bool(self) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"confirm_reentry": "sometimes"})

    def test_confirm_reentry_is_inert_in_blocking_mode(self) -> None:
        """The key validates in blocking mode but blocking is never clean."""
        from cw.models.client import ReviewConfig

        review = ReviewConfig(convergence="blocking", confirm_reentry=True)
        assert review.is_clean is False

    @pytest.mark.parametrize("reentry", [True, False])
    def test_confirm_reentry_is_not_stamped_into_context(self, reentry: bool) -> None:
        """#2807: the codex lane reads it in-process; cw-context.json is unchanged."""
        from cw.models.client import ReviewConfig

        context = ReviewConfig(convergence="clean", confirm_reentry=reentry)
        assert "confirm_reentry" not in context.to_context()

    @pytest.mark.parametrize("convergence", ["blocking", "clean"])
    def test_review_config_to_context_carries_the_tolerance_opt_out(
        self, convergence: str
    ) -> None:
        """#2815: ``default_merge_tolerance`` is stamped in both modes."""
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate(
            {"convergence": convergence, "default_merge_tolerance": False}
        )
        assert review.to_context()["default_merge_tolerance"] is False

    def test_default_merge_tolerance_round_trips_false_from_yaml_shape(self) -> None:
        original = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "review": {"convergence": "clean", "default_merge_tolerance": False},
            }
        )
        restored = ClientConfig.model_validate(original.model_dump(mode="json"))
        assert restored.review.default_merge_tolerance is False

    def test_default_merge_tolerance_rejects_a_non_bool(self) -> None:
        """Pydantic's lax bool takes ``"no"`` as False; a non-boolean word fails."""
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"default_merge_tolerance": "sometimes"})

    @pytest.mark.parametrize("value", [True, False, "sometimes"])
    def test_retired_delta_confirm_key_is_stripped(
        self, value: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#2979: a clients.yaml still carrying the retired key keeps loading."""
        caplog.set_level(logging.WARNING, logger="cw.models.client")
        config = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "review": {
                    "convergence": "clean",
                    "default_merge_delta_confirm": value,
                },
            }
        )

        assert config.review.is_clean
        assert "default_merge_delta_confirm" not in config.review.model_dump()
        assert "default_merge_delta_confirm" not in config.review.to_context()

    def test_retired_key_warns_once_per_process(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from cw.models.client import ReviewConfig

        caplog.set_level(logging.WARNING, logger="cw.models.client")
        payload = {"convergence": "clean", "default_merge_delta_confirm": True}

        ReviewConfig.model_validate(dict(payload))
        ReviewConfig.model_validate(dict(payload))

        warnings = [r for r in caplog.records if "retired setting" in r.getMessage()]
        assert len(warnings) == 1
        assert "default_merge_delta_confirm" in warnings[0].getMessage()
        assert "delete them from clients.yaml" in warnings[0].getMessage()

    def test_strip_does_not_mutate_the_input(self) -> None:
        from cw.models.client import ReviewConfig

        payload = {"default_merge_delta_confirm": True}
        ReviewConfig.model_validate(payload)

        assert payload == {"default_merge_delta_confirm": True}

    def test_a_non_mapping_input_passes_through_the_strip(self) -> None:
        """The strip leaves a non-dict alone; pydantic itself then rejects it."""
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError, match="ReviewConfig"):
            ReviewConfig.model_validate(["default_merge_delta_confirm"])

    def test_no_retired_key_logs_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from cw.models.client import ReviewConfig

        caplog.set_level(logging.WARNING, logger="cw.models.client")
        ReviewConfig.model_validate({"convergence": "clean"})

        assert not [r for r in caplog.records if "retired" in r.getMessage()]

    def test_unknown_key_raises(self) -> None:
        """extra='forbid' rejects an unrecognized top-level key (#1200)."""
        with pytest.raises(ValidationError):
            ClientConfig.model_validate(
                {
                    "name": "test",
                    "workspace_path": Path("/dev/null"),
                    "bogus_field": "x",
                }
            )


_ENGINE_CONVERGENCE_MSG = (
    "review.engine requires review.convergence: clean (got blocking)"
)


class TestReviewAttestationConfig:
    """``review.attestation`` (#3040, RFC 0017 II1): verifier renumber rules."""

    def test_pr_section_defaults_false(self) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate({"attestation": {}})
        assert review.attestation is not None
        assert review.attestation.pr_section is False

    def test_pr_section_round_trips_true(self) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate({"attestation": {"pr_section": True}})
        assert review.attestation is not None
        assert review.attestation.pr_section is True
        again = ReviewConfig.model_validate(review.model_dump())
        assert again.attestation is not None
        assert again.attestation.pr_section is True

    @pytest.mark.parametrize("value", ["maybe", "yes", 0, 1])
    def test_pr_section_rejects_non_bool(self, value: object) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"attestation": {"pr_section": value}})

    def test_unknown_attestation_key_still_rejected(self) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"attestation": {"pr_sectoin": True}})

    def test_default_is_none_in_either_mode(self) -> None:
        from cw.models.client import ReviewConfig

        assert ReviewConfig().attestation is None
        review = ReviewConfig.model_validate(
            {"convergence": "blocking", "attestation": {}}
        )
        assert review.attestation is not None
        assert review.attestation.renumber_patterns == []

    def test_round_trip(self) -> None:
        from cw.models.client import ReviewConfig

        raw = {
            "attestation": {
                "renumber_patterns": [
                    {"path_glob": "db/migrate/*.rb", "line_regex": r"^\s*version:"}
                ]
            }
        }
        review = ReviewConfig.model_validate(raw)
        assert review.attestation is not None
        pattern = review.attestation.renumber_patterns[0]
        assert (pattern.path_glob, pattern.line_regex) == (
            "db/migrate/*.rb",
            r"^\s*version:",
        )
        again = ReviewConfig.model_validate(review.model_dump())
        assert again == review

    @pytest.mark.parametrize(
        "attestation",
        [
            {"bogus": 1},
            {"renumber_patterns": [{"path_glob": "a/*.py", "line_regex": "x", "z": 1}]},
            {"renumber_patterns": [{"path_glob": "a/*.py", "line_regex": "(unclosed"}]},
            {"renumber_patterns": [{"path_glob": "/abs/*.py", "line_regex": "x"}]},
            {"renumber_patterns": [{"path_glob": "a/../b.py", "line_regex": "x"}]},
        ],
    )
    def test_rejects_unknown_keys_bad_regex_and_bad_glob(
        self, attestation: dict[str, object]
    ) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError):
            ReviewConfig.model_validate({"attestation": attestation})


class TestReviewEngineConfig:
    """``review.engine`` (#3036, RFC 0017 S1): the per-client engine opt-in."""

    def test_default_is_none(self) -> None:
        from cw.models.client import ReviewConfig

        assert ReviewConfig().engine is None
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.review.engine is None

    def test_engine_with_clean_convergence_validates(self) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate(
            {"convergence": "clean", "engine": {"skill": "repo-review"}}
        )
        assert review.engine is not None
        assert review.engine.skill == "repo-review"
        assert review.engine.guarded_paths == []
        client = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": "/dev/null",
                "review": {"convergence": "clean", "engine": {"skill": "repo-review"}},
            }
        )
        assert client.review.engine is not None
        assert client.review.engine.skill == "repo-review"

    def test_unknown_engine_sub_key_rejected(self) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError, match="bogus"):
            ReviewConfig.model_validate(
                {"convergence": "clean", "engine": {"skill": "x", "bogus": 1}}
            )

    def test_unknown_key_direct_rejected(self) -> None:
        from cw.models.client import ReviewEngineConfig

        with pytest.raises(ValidationError):
            ReviewEngineConfig.model_validate({"skill": "x", "enabled": True})

    def test_missing_skill_rejected(self) -> None:
        from cw.models.client import ReviewEngineConfig

        with pytest.raises(ValidationError):
            ReviewEngineConfig.model_validate({})

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "a/b",
            "../x",
            "a..b",
            "a:b",
            "plugin:skill",
            "a b",
            " x",
            "x ",
            "x\n",
            "-x",
            ".x",
        ],
    )
    def test_bad_skill_name_rejected(self, bad: str) -> None:
        from cw.models.client import ReviewEngineConfig

        with pytest.raises(ValidationError) as excinfo:
            ReviewEngineConfig(skill=bad)
        assert repr(bad) in str(excinfo.value)

    @pytest.mark.parametrize("good", ["repo-review", "a.b_c-1", "R2"])
    def test_good_skill_name_accepted(self, good: str) -> None:
        from cw.models.client import ReviewEngineConfig

        assert ReviewEngineConfig(skill=good).skill == good

    def test_skill_name_pattern_constant(self) -> None:
        from cw.models.client import ENGINE_SKILL_NAME_RE

        assert ENGINE_SKILL_NAME_RE == r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"

    def test_guarded_paths_accepts_globs(self) -> None:
        from cw.models.client import ReviewEngineConfig

        globs = ["scripts/**", "tools/validate.py", "a/*.sh"]
        engine = ReviewEngineConfig(skill="x", guarded_paths=globs)
        assert engine.guarded_paths == globs

    @pytest.mark.parametrize("bad", ["/abs/x", "a/../b", "..", "", "a/", "./a"])
    def test_bad_guarded_path_rejected(self, bad: str) -> None:
        from cw.models.client import ReviewEngineConfig

        with pytest.raises(ValidationError) as excinfo:
            ReviewEngineConfig(skill="x", guarded_paths=["ok/**", bad])
        text = str(excinfo.value)
        assert f"guarded_paths entry {bad!r}" in text

    def test_guarded_paths_cap(self) -> None:
        from cw.models.client import MAX_ENGINE_GUARDED_PATHS, ReviewEngineConfig

        assert MAX_ENGINE_GUARDED_PATHS == 32
        at_cap = [f"g{i}" for i in range(MAX_ENGINE_GUARDED_PATHS)]
        assert (
            len(ReviewEngineConfig(skill="x", guarded_paths=at_cap).guarded_paths) == 32
        )

        over = [f"g{i}" for i in range(MAX_ENGINE_GUARDED_PATHS + 1)]
        with pytest.raises(ValidationError) as excinfo:
            ReviewEngineConfig(skill="x", guarded_paths=over)
        text = str(excinfo.value)
        assert "33" in text
        assert "32" in text
        assert "index 32" in text
        assert "'g32'" in text

    def test_repo_glob_keeps_paths_prefix(self) -> None:
        from cw.models.client import MechanicalConflictRepairConfig

        with pytest.raises(ValidationError, match="paths entry '/abs'"):
            MechanicalConflictRepairConfig(
                paths=["/abs"], repair_command=["x"], verify_command=["y"]
            )

    def test_default_convergence_rejected(self) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError) as excinfo:
            ReviewConfig.model_validate({"engine": {"skill": "repo-review"}})
        assert _ENGINE_CONVERGENCE_MSG in str(excinfo.value)

    @pytest.mark.parametrize(
        "payload",
        [
            {"engine": {"skill": "repo-review"}, "convergence": "blocking"},
            {"convergence": "blocking", "engine": {"skill": "repo-review"}},
        ],
        ids=["engine-first", "convergence-first"],
    )
    def test_explicit_blocking_rejected(self, payload: dict[str, object]) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError) as excinfo:
            ReviewConfig.model_validate(payload)
        assert _ENGINE_CONVERGENCE_MSG in str(excinfo.value)

    @pytest.mark.parametrize(
        "text",
        [
            "engine:\n  skill: repo-review\nconvergence: blocking\n",
            "convergence: blocking\nengine:\n  skill: repo-review\n",
        ],
        ids=["engine-first", "convergence-first"],
    )
    def test_yaml_blocking_rejected(self, text: str) -> None:
        from cw.models.client import ReviewConfig

        with pytest.raises(ValidationError) as excinfo:
            ReviewConfig.model_validate(yaml.safe_load(text))
        assert _ENGINE_CONVERGENCE_MSG in str(excinfo.value)

    def test_client_config_default_convergence_rejected(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            ClientConfig.model_validate(
                {
                    "name": "test",
                    "workspace_path": "/dev/null",
                    "review": {"engine": {"skill": "x"}},
                }
            )
        assert _ENGINE_CONVERGENCE_MSG in str(excinfo.value)

    @pytest.mark.parametrize(
        "payload",
        [
            {"engine": {"skill": "repo-review"}, "convergence": "clean"},
            {"convergence": "clean", "engine": {"skill": "repo-review"}},
        ],
        ids=["engine-first", "convergence-first"],
    )
    def test_clean_accepted_in_both_orders(self, payload: dict[str, object]) -> None:
        from cw.models.client import ReviewConfig

        review = ReviewConfig.model_validate(payload)
        assert review.engine is not None

    def test_blocking_without_engine_accepted(self) -> None:
        from cw.models.client import ReviewConfig

        assert ReviewConfig.model_validate({"convergence": "blocking"}).engine is None
        assert ReviewConfig().engine is None

    def test_round_trip(self) -> None:
        original = ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": Path("/dev/null"),
                "review": {
                    "convergence": "clean",
                    "engine": {"skill": "repo-review", "guarded_paths": ["scripts/**"]},
                },
            }
        )
        data = original.model_dump(mode="json")
        restored = ClientConfig.model_validate(data)
        assert restored == original
        assert restored.review.engine is not None
        assert restored.review.engine.guarded_paths == ["scripts/**"]

    def test_to_context_carries_engine(self) -> None:
        from cw.models.client import ReviewConfig, ReviewEngineConfig

        review = ReviewConfig(
            convergence="clean",
            engine=ReviewEngineConfig(
                skill="repo-review", guarded_paths=["scripts/**"]
            ),
        )
        context = review.to_context()
        assert set(context) == {
            "convergence",
            "max_cycles",
            "confirm_backend",
            "default_merge_tolerance",
            "engine",
        }
        assert context["engine"] == {
            "skill": "repo-review",
            "guarded_paths": ["scripts/**"],
        }

    def test_docstring_states_lane_scope(self) -> None:
        from cw.models.client import ReviewEngineConfig

        doc = ReviewEngineConfig.__doc__
        assert doc is not None
        assert "I1" in doc
        assert "cw doctor" in doc


class TestCwState:
    def test_empty_state(self) -> None:
        state = CwState()
        assert state.sessions == []
        assert state.active_sessions() == []
        assert state.backgrounded_sessions() == []
        assert state.idled_sessions() == []

    def test_active_sessions_filter(self, sample_state: CwState) -> None:
        active = sample_state.active_sessions()
        assert len(active) == 1
        assert active[0].id == "sess0001"

    def test_backgrounded_sessions_filter(self, sample_state: CwState) -> None:
        bg = sample_state.backgrounded_sessions()
        assert len(bg) == 1
        assert bg[0].id == "sess0002"

    def test_find_session_returns_match(self, sample_state: CwState) -> None:
        result = sample_state.find_session("test-client", "impl")
        assert result is not None
        assert result.id == "sess0001"

    def test_find_session_returns_none_on_miss(self, sample_state: CwState) -> None:
        result = sample_state.find_session("nonexistent", "impl")
        assert result is None

    def test_find_session_skips_completed(self, sample_state: CwState) -> None:
        result = sample_state.find_session("other-client", "impl")
        assert result is None

    def test_find_session_returns_most_recent(self) -> None:
        state = CwState(
            sessions=[
                Session(
                    id="old",
                    name="c/impl",
                    client="c",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=Path("/dev/null"),
                ),
                Session(
                    id="new",
                    name="c/impl",
                    client="c",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.BACKGROUNDED,
                    workspace_path=Path("/dev/null"),
                ),
            ]
        )
        result = state.find_session("c", "impl")
        assert result is not None
        assert result.id == "new"

    def test_find_by_name(self, sample_state: CwState) -> None:
        result = sample_state.find_by_name_or_id("test-client/impl")
        assert result is not None
        assert result.id == "sess0001"

    def test_find_by_id(self, sample_state: CwState) -> None:
        result = sample_state.find_by_name_or_id("sess0002")
        assert result is not None
        assert result.name == "test-client/idea"

    def test_find_by_name_or_id_returns_none(self, sample_state: CwState) -> None:
        result = sample_state.find_by_name_or_id("nonexistent")
        assert result is None

    @staticmethod
    def _same_named_state() -> CwState:
        return CwState(
            sessions=[
                Session(
                    id="first",
                    name="c/impl",
                    client="c",
                    purpose=SessionPurpose.IMPL,
                    workspace_path=Path("/dev/null"),
                ),
                Session(
                    id="second",
                    name="c/impl",
                    client="c",
                    purpose=SessionPurpose.IMPL,
                    workspace_path=Path("/dev/null"),
                ),
            ]
        )

    def test_find_by_name_or_id_ambiguous_name_raises(self) -> None:
        """#2237: a name shared by several sessions raises, listing every id."""
        from cw.exceptions import AmbiguousSessionIdentifierError

        state = self._same_named_state()
        with pytest.raises(AmbiguousSessionIdentifierError) as excinfo:
            state.find_by_name_or_id("c/impl")
        message = str(excinfo.value)
        assert "first" in message
        assert "second" in message
        assert {s.id for s in excinfo.value.candidates} == {"first", "second"}

    def test_find_by_name_or_id_ambiguous_name_id_still_resolves(self) -> None:
        """An id is unique by construction, so it resolves despite the shared name."""
        state = self._same_named_state()
        for sid in ("first", "second"):
            result = state.find_by_name_or_id(sid)
            assert result is not None
            assert result.id == sid

    def test_idled_sessions_filter(self) -> None:
        state = CwState(
            sessions=[
                Session(
                    id="s1",
                    name="c/impl",
                    client="c",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.IDLE,
                    workspace_path=Path("/dev/null"),
                ),
                Session(
                    id="s2",
                    name="c/debt",
                    client="c",
                    purpose=SessionPurpose.DEBT,
                    status=SessionStatus.ACTIVE,
                    workspace_path=Path("/dev/null"),
                ),
            ]
        )
        idled = state.idled_sessions()
        assert len(idled) == 1
        assert idled[0].id == "s1"

    def test_idle_at_defaults_to_none(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.idle_at is None


class TestSessionLinkageFields:
    def test_defaults_are_none_and_empty(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.parent_session_id is None
        assert s.worker_session_ids == []

    def test_worker_session_ids_instances_are_independent(self) -> None:
        s1 = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        s2 = Session(
            name="c/idea",
            client="c",
            purpose=SessionPurpose.IDEA,
            workspace_path=Path("/dev/null"),
        )
        s1.worker_session_ids.append("abc123")
        assert s2.worker_session_ids == []

    def test_linkage_fields_populated_round_trip(self) -> None:
        s = Session(
            id="parent01",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
            parent_session_id="root0001",
            worker_session_ids=["abc123", "def456"],
        )
        json_str = s.model_dump_json()
        restored = Session.model_validate_json(json_str)
        assert restored.parent_session_id == "root0001"
        assert restored.worker_session_ids == ["abc123", "def456"]
        assert restored == s

    def test_default_linkage_fields_round_trip(self) -> None:
        s = Session(
            id="solo0001",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        json_str = s.model_dump_json()
        restored = Session.model_validate_json(json_str)
        assert restored.parent_session_id is None
        assert restored.worker_session_ids == []
        assert restored == s


class TestSessionLastResult:
    def test_default_is_none(self) -> None:
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert s.last_result is None

    def test_round_trip_preserves_dict(self) -> None:
        payload = {"schema_version": 1, "status": "shipped", "ticket_id": "X"}
        s = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
            last_result=payload,
        )
        restored = Session.model_validate_json(s.model_dump_json())
        assert restored.last_result == payload


class TestCompletionReason:
    def test_enum_values(self) -> None:
        assert CompletionReason.USER.value == "user"
        assert CompletionReason.HANDOFF.value == "handoff"
        assert CompletionReason.CRASHED.value == "crashed"
        assert CompletionReason.NORMAL.value == "normal"
        assert CompletionReason.TIMED_OUT.value == "timed_out"
        assert CompletionReason.USAGE_LIMITED.value == "usage_limited"

    def test_all_values(self) -> None:
        assert len(CompletionReason) == 6

    def test_usage_limited_round_trips_on_session(self) -> None:
        """#2324: a mid-turn usage-limit close persists and reloads intact."""
        session = _make_daemon_session(
            status=SessionStatus.COMPLETED,
            completed_reason=CompletionReason.USAGE_LIMITED,
            reap_reason=ReapReason.USAGE_LIMIT_MID_TURN,
        )

        dumped = session.model_dump(mode="json")
        restored = Session.model_validate(dumped)

        assert dumped["completed_reason"] == "usage_limited"
        assert dumped["reap_reason"] == "usage_limit_mid_turn"
        assert restored.completed_reason is CompletionReason.USAGE_LIMITED
        assert restored.reap_reason is ReapReason.USAGE_LIMIT_MID_TURN


class TestReapReasonUsageLimitMidTurn:
    def test_value_distinct_from_terminal_cutoff(self) -> None:
        """#2324: the roster-present mid-turn path owns its own reap reason."""
        assert ReapReason.USAGE_LIMIT_MID_TURN.value == "usage_limit_mid_turn"
        mid_turn: str = ReapReason.USAGE_LIMIT_MID_TURN
        assert mid_turn != ReapReason.USAGE_LIMIT_CUTOFF


class TestReapReasonRoutedResultStranded:
    def test_value_is_distinct(self) -> None:
        """#2524: the stranded routed-result close owns its own reap reason."""
        assert ReapReason.ROUTED_RESULT_STRANDED.value == "routed_result_stranded"
        others = [r for r in ReapReason if r is not ReapReason.ROUTED_RESULT_STRANDED]
        assert ReapReason.ROUTED_RESULT_STRANDED.value not in {r.value for r in others}


class TestReapReasonUnownedRunningRow:
    def test_value_is_distinct(self) -> None:
        """#3328: the unowned-running park owns its own disposition value."""
        assert ReapReason.UNOWNED_RUNNING_ROW.value == "unowned_running_row"
        others = [r for r in ReapReason if r is not ReapReason.UNOWNED_RUNNING_ROW]
        assert ReapReason.UNOWNED_RUNNING_ROW.value not in {r.value for r in others}


def _legacy_ceiling_predicate(s: Session, name: str) -> bool:
    """The inline ceiling expression dispatch used before #2524, verbatim."""
    return (
        s.client == name
        and s.origin == SessionOrigin.DAEMON
        and s.status in (SessionStatus.ACTIVE, SessionStatus.IDLE)
    )


class TestCountsTowardClientCeiling:
    """#2524 R4(c): the extracted predicate is byte-identical to the inline
    comprehension it replaced in dispatch/tick.py and dispatch/gating/usage_limit.py."""

    @pytest.mark.parametrize(
        ("status", "origin", "client"),
        list(itertools.product(SessionStatus, SessionOrigin, ("client-a", "client-b"))),
    )
    def test_matches_legacy_oracle(
        self, status: SessionStatus, origin: SessionOrigin, client: str
    ) -> None:
        session = _make_daemon_session(status=status, origin=origin, client=client)

        assert counts_toward_client_ceiling(
            session, "client-a"
        ) is _legacy_ceiling_predicate(session, "client-a")

    @pytest.mark.parametrize(
        ("status", "origin", "client"),
        list(itertools.product(SessionStatus, SessionOrigin, ("client-a", "client-b"))),
    )
    def test_registered_orchestrator_never_counts(
        self, status: SessionStatus, origin: SessionOrigin, client: str
    ) -> None:
        """#3789: a session registered by ``cw orchestrator-start`` uses no slot."""
        session = _make_daemon_session(
            is_orchestrator=True, status=status, origin=origin, client=client
        )

        assert counts_toward_client_ceiling(session, "client-a") is False

    def test_unregistered_active_and_idle_daemon_still_counts(self) -> None:
        """#3789: only the explicit flag exempts; a leaked worker still counts."""
        for status in (SessionStatus.ACTIVE, SessionStatus.IDLE):
            session = _make_daemon_session(status=status)

            assert session.is_orchestrator is False
            assert counts_toward_client_ceiling(session, "client-a") is True

    def test_session_is_orchestrator_defaults_false(self) -> None:
        assert _make_daemon_session().is_orchestrator is False

    def test_is_orchestrator_round_trips_and_legacy_row_loads_false(self) -> None:
        """#3789: a pre-upgrade row (no key) loads False; a True flag survives JSON."""
        registered = _make_daemon_session(is_orchestrator=True)
        dumped = registered.model_dump(mode="json")
        assert dumped["is_orchestrator"] is True
        assert Session.model_validate(dumped).is_orchestrator is True

        legacy = dict(dumped)
        del legacy["is_orchestrator"]
        assert Session.model_validate(legacy).is_orchestrator is False


class TestOrchestratorConfigLegacyDefault:
    """Migration of legacy ``per_client_max_parallel.default`` (issue #145)."""

    def test_lifts_legacy_default_into_top_level_field(self) -> None:
        """A stray ``default`` key under per_client_max_parallel is promoted
        to ``default_max_parallel`` and removed from the per-client dict.
        """
        config = OrchestratorConfig.model_validate(
            {
                "per_client_max_parallel": {"default": 5, "real-client": 2},
            }
        )
        assert config.default_max_parallel == 5
        assert config.per_client_max_parallel == {"real-client": 2}
        assert "default" not in config.per_client_max_parallel

    def test_explicit_default_max_parallel_wins_over_legacy(self) -> None:
        """If both new and legacy keys are present, the explicit field wins."""
        config = OrchestratorConfig.model_validate(
            {
                "default_max_parallel": 7,
                "per_client_max_parallel": {"default": 5},
            }
        )
        assert config.default_max_parallel == 7

    def test_no_legacy_key_leaves_default_at_one(self) -> None:
        """Default fallback is 1 when neither field is set."""
        config = OrchestratorConfig()
        assert config.default_max_parallel == 1

    def test_unknown_key_raises(self) -> None:
        """extra='forbid' rejects an unrecognized top-level key (#1200)."""
        with pytest.raises(ValidationError):
            OrchestratorConfig.model_validate({"bogus_field": "x"})


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (
            OrchestratorEventType.STAGE_ENTERED,
            {
                "session_id": "abc12345",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "prev_stage": "s1_plan_reviewed",
                "started_at": "2026-05-23T13:01:42Z",
            },
        ),
        (
            OrchestratorEventType.STAGE_ERRORED,
            {
                "session_id": "abc12345",
                "ticket_id": "173",
                "stage": "s2_impl_started",
                "started_at": "2026-05-23T13:01:42Z",
                "error_kind": "agent_block",
            },
        ),
    ],
)
def test_stage_event_types_round_trip(
    event_type: OrchestratorEventType,
    payload: dict[str, str],
) -> None:
    """STAGE_ENTERED / STAGE_ERRORED survive a Pydantic model round-trip."""
    event = OrchestratorEvent(type=event_type, payload=payload)
    restored = OrchestratorEvent.model_validate_json(event.model_dump_json())
    assert restored.type is event_type
    assert restored.payload == payload


def test_orchestrator_event_type_includes_needs_sync() -> None:
    """TICKET_NEEDS_SYNC event type has correct string value."""
    assert OrchestratorEventType.TICKET_NEEDS_SYNC.value == "ticket.needs_sync"


def test_orchestrator_event_type_includes_reap_authorized() -> None:
    """SESSION_REAP_AUTHORIZED event type has correct string value."""
    assert (
        OrchestratorEventType.SESSION_REAP_AUTHORIZED.value == "session.reap_authorized"
    )


class TestQueueItemStatusBlockedOnUser:
    def test_blocked_on_user_value(self) -> None:
        assert QueueItemStatus.BLOCKED_ON_USER.value == "blocked_on_user"

    def test_all_queue_statuses(self) -> None:
        # PENDING, RUNNING, COMPLETED, FAILED, CANCELLED, BLOCKED_ON_USER,
        # AWAITING_OPERATOR_SIGNOFF (#990)
        assert len(QueueItemStatus) == 7

    def test_blocked_on_user_not_in_running(self) -> None:
        store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="T-1",
                    client="c",
                    status=QueueItemStatus.BLOCKED_ON_USER,
                ),
                TicketTask(
                    ticket_id="T-2",
                    client="c",
                    status=QueueItemStatus.RUNNING,
                ),
            ]
        )
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "T-2"
        assert all(t.ticket_id != "T-1" for t in running)


class TestOrchestratorEventTypeSessionNeedsAttention:
    def test_session_needs_attention_value(self) -> None:
        assert (
            OrchestratorEventType.SESSION_NEEDS_ATTENTION.value
            == "session.needs_attention"
        )


class TestOrchestratorEventTypeSessionMessageSent:
    """``cw session send``'s inbox-append event (#2212)."""

    def test_session_message_sent_value(self) -> None:
        assert (
            OrchestratorEventType.SESSION_MESSAGE_SENT.value == "session.message_sent"
        )

    def test_round_trips_with_its_payload(self) -> None:
        payload = {
            "session_id": "abc12345",
            "session_name": "c/auto-dev/2212",
            "client": "c",
            "message_id": "msg00001",
            "author": "matt",
        }
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_MESSAGE_SENT, payload=payload
        )
        restored = OrchestratorEvent.model_validate_json(event.model_dump_json())
        assert restored.type is OrchestratorEventType.SESSION_MESSAGE_SENT
        assert restored.payload == payload


class TestCostFields:
    def test_cost_fields_default_none(self) -> None:
        sess = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
        )
        assert sess.cost_usd is None
        assert sess.cost_breakdown is None

    def test_cost_fields_round_trip(self) -> None:
        sess = Session(
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/dev/null"),
            cost_usd=1.5,
            cost_breakdown={"model-a": 1.5},
        )
        dumped = sess.model_dump(mode="json")
        restored = Session.model_validate(dumped)
        assert restored.cost_usd == 1.5
        assert restored.cost_breakdown == {"model-a": 1.5}

    def test_ticket_task_total_cost_usd_defaults_none(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c")
        assert task.total_cost_usd is None

    def test_ticket_task_total_cost_round_trip(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c", total_cost_usd=3.14)
        dumped = task.model_dump(mode="json")
        restored = TicketTask.model_validate(dumped)
        assert restored.total_cost_usd == pytest.approx(3.14)

    def test_ticket_task_last_blocked_result_defaults_to_none(self) -> None:
        """GitHub #1266: new diagnostic field defaults to None (schema v19)."""
        task = TicketTask(ticket_id="T-1", client="c")
        assert task.last_blocked_result is None

    def test_ticket_task_last_blocked_result_round_trip(self) -> None:
        task = TicketTask(
            ticket_id="T-1",
            client="c",
            last_blocked_result={
                "status": "blocked",
                "blocker": {"reason": "status_unknown"},
            },
        )
        dumped = task.model_dump(mode="json")
        restored = TicketTask.model_validate(dumped)
        assert restored.last_blocked_result == {
            "status": "blocked",
            "blocker": {"reason": "status_unknown"},
        }


class TestTicketTaskFindingDispositions:
    """GitHub #1838: the cross-round adjudication ledger field (schema v31)."""

    def test_defaults_to_an_empty_dict(self) -> None:
        assert TicketTask(ticket_id="T-1", client="c").finding_dispositions == {}

    def test_round_trips_through_json(self) -> None:
        task = TicketTask(
            ticket_id="T-1",
            client="c",
            finding_dispositions={
                "src/cw/foo.py::bug here": FindingDisposition(
                    outcome="REJECTED",
                    rationale="settled by the operator",
                    recorded_at="2026-08-16T00:00:00Z",
                )
            },
        )
        restored = TicketTask.model_validate(task.model_dump(mode="json"))
        entry = restored.finding_dispositions["src/cw/foo.py::bug here"]
        assert entry.outcome == "REJECTED"
        assert entry.rationale == "settled by the operator"
        assert entry.recorded_at == "2026-08-16T00:00:00Z"

    def test_legacy_pre_v31_row_loads_with_an_empty_ledger(self) -> None:
        """A persisted row from before the field existed must still load."""
        legacy = {
            "ticket_id": "T-1",
            "client": "c",
            "priority": 0,
            "status": "pending",
        }
        assert TicketTask.model_validate(legacy).finding_dispositions == {}


class TestFalseParkRecoveryBackoffFields:
    """GitHub #1030: new TicketTask backoff-state fields for concierge recipe 1."""

    def test_defaults(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c")
        assert task.false_park_recovery_count == 0
        assert task.false_park_recovery_next_eligible_at is None

    def test_round_trip(self) -> None:
        next_eligible = datetime(2026, 7, 8, 12, 0, 0, tzinfo=UTC)
        task = TicketTask(
            ticket_id="T-1",
            client="c",
            false_park_recovery_count=2,
            false_park_recovery_next_eligible_at=next_eligible,
        )
        dumped = task.model_dump(mode="json")
        restored = TicketTask.model_validate(dumped)
        assert restored.false_park_recovery_count == 2
        assert restored.false_park_recovery_next_eligible_at == next_eligible


class TestComputedScopeTierField:
    """GitHub #1050: pipeline-computed scope tier stamped by dispatch."""

    def test_ticket_task_computed_scope_tier_defaults_none(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c")
        assert task.computed_scope_tier is None


class TestConciergeRecoveryBackoffArmedEventType:
    def test_value(self) -> None:
        assert (
            OrchestratorEventType.CONCIERGE_RECOVERY_BACKOFF_ARMED.value
            == "concierge.recovery_backoff_armed"
        )


class TestLaneConfig:
    def test_default_fields(self) -> None:
        """LaneConfig has correct defaults when instantiated with only name."""
        lane = LaneConfig(name="default")
        assert lane.max_parallel == 1
        assert lane.priority == 0
        assert lane.paused is False
        assert lane.description == ""
        assert lane.reap_policy is None

    def test_reap_policy_uses_enum(self) -> None:
        """reap_policy is a ReapPolicy instance when explicitly set."""
        lane = LaneConfig(name="fast", reap_policy=ReapPolicy.SIGNAL_ONLY)
        assert isinstance(lane.reap_policy, ReapPolicy)
        assert lane.reap_policy == ReapPolicy.SIGNAL_ONLY

    def test_name_required(self) -> None:
        """LaneConfig without name raises ValidationError."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            LaneConfig()  # type: ignore[call-arg]

    def test_empty_name_raises(self) -> None:
        """Empty lane name raises ValidationError."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            LaneConfig(name="")

    def test_unknown_key_raises(self) -> None:
        """extra='forbid' rejects an unrecognized top-level key (#1200)."""
        with pytest.raises(ValidationError):
            LaneConfig.model_validate({"name": "x", "bogus_field": "x"})

    def test_typo_review_recipies_raises(self) -> None:
        """The ticket's own motivating typo (review_recipies) is caught at the
        model level via extra='forbid', not just the field validator's
        recognized-key check on the correctly-spelled field (#1200)."""
        with pytest.raises(ValidationError):
            LaneConfig(name="x", review_recipies={"address_review": True})  # type: ignore[call-arg]


class TestBusyWaitGuardConfigBounds:
    """#1946 review gate: repeat_threshold <= 1 makes _repeat_threshold_tripped's
    ``matching >= repeat_threshold - 1`` condition always true, blocking every
    non-bare-noop Bash call on its first occurrence. Field(ge=...) must reject
    that at both the global and lane-override level."""

    def test_global_repeat_threshold_rejects_one(self) -> None:
        with pytest.raises(ValidationError):
            OrchestratorConfig(busy_wait_guard_repeat_threshold=1)

    def test_global_repeat_threshold_accepts_two(self) -> None:
        config = OrchestratorConfig(busy_wait_guard_repeat_threshold=2)
        assert config.busy_wait_guard_repeat_threshold == 2

    def test_global_window_seconds_rejects_zero(self) -> None:
        with pytest.raises(ValidationError):
            OrchestratorConfig(busy_wait_guard_window_seconds=0)

    def test_global_window_seconds_accepts_one(self) -> None:
        config = OrchestratorConfig(busy_wait_guard_window_seconds=1)
        assert config.busy_wait_guard_window_seconds == 1

    def test_lane_repeat_threshold_rejects_one(self) -> None:
        with pytest.raises(ValidationError):
            LaneConfig(name="x", busy_wait_guard_repeat_threshold=1)

    def test_lane_repeat_threshold_accepts_none(self) -> None:
        lane = LaneConfig(name="x")
        assert lane.busy_wait_guard_repeat_threshold is None

    def test_lane_window_seconds_rejects_zero(self) -> None:
        with pytest.raises(ValidationError):
            LaneConfig(name="x", busy_wait_guard_window_seconds=0)


class TestModelPrices:
    """``ModelPrice`` and ``StageExecutorConfig.model_prices`` (#3063, R3)."""

    _PRICE: ClassVar[dict[str, float]] = {
        "input_usd_per_mtok": 1.25,
        "cached_input_usd_per_mtok": 0.125,
        "output_usd_per_mtok": 10.0,
    }

    def test_defaults_to_an_empty_map(self) -> None:
        assert StageExecutorConfig().model_prices == {}

    def test_valid_price_map_validates(self) -> None:
        cfg = StageExecutorConfig.model_validate(
            {
                "backend": "codex",
                "model": "gpt-x",
                "model_prices": {"gpt-x": self._PRICE},
            }
        )

        assert cfg.model_prices["gpt-x"] == ModelPrice(**self._PRICE)

    @pytest.mark.parametrize(
        "field",
        ["input_usd_per_mtok", "cached_input_usd_per_mtok", "output_usd_per_mtok"],
    )
    def test_negative_price_is_rejected(self, field: str) -> None:
        with pytest.raises(ValidationError):
            ModelPrice(**{**self._PRICE, field: -0.01})

    def test_unknown_price_key_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ModelPrice.model_validate({**self._PRICE, "bogus": 1})

    @pytest.mark.parametrize("key", ["", "  "])
    def test_empty_model_key_is_rejected(self, key: str) -> None:
        with pytest.raises(ValidationError):
            StageExecutorConfig.model_validate({"model_prices": {key: self._PRICE}})

    def test_price_map_is_honoured_on_a_non_codex_backend(self) -> None:
        # opencode prices by model too, so the map is not codex-only.
        cfg = StageExecutorConfig.model_validate(
            {"backend": "opencode", "model_prices": {"m": self._PRICE}}
        )

        assert "m" in cfg.model_prices


class TestStageExecutorConfigExtraForbid:
    """RFC 0005 A1 (dormant); extra='forbid' coverage added by #1200."""

    def test_defaults(self) -> None:
        executor = StageExecutorConfig()
        assert executor.backend == "claude-native"
        assert executor.model is None
        assert "endpoint" not in StageExecutorConfig.model_fields

    def test_unknown_key_raises(self) -> None:
        with pytest.raises(ValidationError):
            StageExecutorConfig.model_validate({"bogus_field": "x"})

    def test_reasoning_effort_defaults_to_high(self) -> None:
        # #1711 R1: the field default is the default tier of lane > client >
        # default, so a bare config pins high.
        assert StageExecutorConfig().reasoning_effort is ReasoningEffort.HIGH

    def test_reasoning_effort_explicit_null_unpins(self) -> None:
        cfg = StageExecutorConfig(backend="codex", reasoning_effort=None)
        assert cfg.reasoning_effort is None

    def test_high_default_does_not_trip_codex_only_check(self) -> None:
        # Only an explicit level on a non-codex backend is an error; the
        # default riding along on a claude-native stage is not.
        cfg = StageExecutorConfig(backend="claude-native", model="m")
        assert cfg.reasoning_effort is ReasoningEffort.HIGH

    def test_explicit_null_on_non_codex_backend_is_allowed(self) -> None:
        # An explicit null pins nothing, so it cannot look pinned-but-ignored.
        cfg = StageExecutorConfig(backend="claude-native", reasoning_effort=None)
        assert cfg.reasoning_effort is None

    def test_reasoning_effort_accepts_codex_level(self) -> None:
        cfg = StageExecutorConfig.model_validate(
            {"backend": "codex", "reasoning_effort": "max"}
        )
        assert cfg.reasoning_effort is ReasoningEffort.MAX

    def test_reasoning_effort_rejects_unknown_level(self) -> None:
        with pytest.raises(ValidationError):
            StageExecutorConfig.model_validate(
                {"backend": "codex", "reasoning_effort": "maximum"}
            )

    def test_reasoning_effort_rejects_non_codex_backend(self) -> None:
        with pytest.raises(ValidationError, match="only honored by the codex"):
            StageExecutorConfig.model_validate({"reasoning_effort": "max"})

    # -- #1767: per-role codex sandbox modes --------------------------------

    def test_sandbox_modes_default_per_role(self) -> None:
        cfg = StageExecutorConfig()
        assert cfg.reviewer_sandbox_mode is SandboxMode.READ_ONLY
        assert cfg.fix_sandbox_mode is SandboxMode.WORKSPACE_WRITE

    def test_codex_backend_rejects_writable_reviewer(self) -> None:
        msg = (
            "reviewer_sandbox_mode must remain read-only until reviewer "
            "mutations are audited and reversible"
        )
        with pytest.raises(ValidationError, match=re.escape(msg)):
            StageExecutorConfig.model_validate(
                {"backend": "codex", "reviewer_sandbox_mode": "workspace-write"}
            )

    @pytest.mark.parametrize("field", ["reviewer_sandbox_mode", "fix_sandbox_mode"])
    @pytest.mark.parametrize("value", ["bogus", "danger-full-access"])
    def test_unknown_sandbox_mode_rejected(self, field: str, value: str) -> None:
        with pytest.raises(ValidationError):
            StageExecutorConfig.model_validate({"backend": "codex", field: value})

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("reviewer_sandbox_mode", "workspace-write"),
            ("fix_sandbox_mode", "read-only"),
        ],
    )
    def test_explicit_non_default_on_non_codex_backend_rejected(
        self, field: str, value: str
    ) -> None:
        with pytest.raises(
            ValidationError, match=f"{field} is only honored by the codex"
        ):
            StageExecutorConfig.model_validate({field: value})

    def test_explicit_defaults_on_non_codex_backend_are_allowed(self) -> None:
        # model_fields_set semantics: an explicit default changes nothing,
        # and the defaults riding on a claude-native stage never trip it.
        cfg = StageExecutorConfig.model_validate(
            {
                "backend": "claude-native",
                "reviewer_sandbox_mode": "read-only",
                "fix_sandbox_mode": "workspace-write",
            }
        )
        assert cfg.reviewer_sandbox_mode is SandboxMode.READ_ONLY
        assert StageExecutorConfig(backend="claude-native", model="m")

    def test_fix_sandbox_mode_read_only_rejected(self) -> None:
        msg = (
            "fix_sandbox_mode must not be read-only: the fix loop edits files, "
            "so a read-only sandbox would silently no-op every fix"
        )
        with pytest.raises(ValidationError, match=re.escape(msg)):
            StageExecutorConfig.model_validate(
                {"backend": "codex", "fix_sandbox_mode": "read-only"}
            )

    def test_read_only_reviewer_logs_no_boundary_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="cw.models.orchestrator_config"):
            StageExecutorConfig(backend="codex")
        assert not any("report/fix boundary" in r.getMessage() for r in caplog.records)


_REMOVED_LOCAL_MESSAGE_PARTS = (
    "removed",
    "#3995",
    "opencode",
    "codex",
    "claude-native",
)
_STAGE_LOGGER = "cw.models.orchestrator_config.stage"


def _client_payload(**pipeline: object) -> dict[str, object]:
    return {"name": "c", "workspace_path": "/dev/null", **pipeline}


class TestRemovedLocalBackend:
    """#3995: ``backend: local`` fails loudly; a stray ``endpoint`` is stripped."""

    def test_local_backend_is_rejected_with_the_removal_message(self) -> None:
        with pytest.raises(ValidationError) as raised:
            StageExecutorConfig(backend="local")
        text = str(raised.value)
        for part in _REMOVED_LOCAL_MESSAGE_PARTS:
            assert part in text

    def test_unknown_backend_still_constructs(self) -> None:
        assert StageExecutorConfig(backend="bogus").backend == "bogus"

    def test_client_pipeline_rejects_local(self) -> None:
        payload = _client_payload(
            pipeline={"executors": {"impl": {"backend": "local"}}}
        )
        with pytest.raises(ValidationError, match="removed"):
            ClientConfig.model_validate(payload)

    def test_lane_pipeline_rejects_local(self) -> None:
        payload = _client_payload(
            lanes=[
                {
                    "name": "fast",
                    "pipeline": {"executors": {"impl": {"backend": "local"}}},
                }
            ]
        )
        with pytest.raises(ValidationError, match="removed"):
            ClientConfig.model_validate(payload)

    def test_endpoint_is_stripped_and_not_a_field(self) -> None:
        cfg = StageExecutorConfig.model_validate(
            {"backend": "opencode", "endpoint": "http://localhost:1234/v1"}
        )
        assert cfg.backend == "opencode"
        assert not hasattr(cfg, "endpoint")

    def test_endpoint_warns_once_per_process(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = {"backend": "opencode", "endpoint": "http://x"}
        with caplog.at_level(logging.WARNING, logger=_STAGE_LOGGER):
            StageExecutorConfig.model_validate(payload)
            StageExecutorConfig.model_validate(payload)
        warnings = [r for r in caplog.records if "endpoint" in r.getMessage()]
        assert len(warnings) == 1
        assert "#3995" in warnings[0].getMessage()

    def test_three_stage_executors_with_endpoint_warn_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        executors = {
            stage: {"backend": "opencode", "endpoint": "http://x"}
            for stage in ("plan", "impl", "review")
        }
        with caplog.at_level(logging.WARNING, logger=_STAGE_LOGGER):
            ClientConfig.model_validate(
                _client_payload(pipeline={"executors": executors})
            )
        assert len([r for r in caplog.records if "endpoint" in r.getMessage()]) == 1

    def test_no_endpoint_logs_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger=_STAGE_LOGGER):
            StageExecutorConfig.model_validate({"backend": "opencode"})
        assert caplog.records == []

    def test_endpoint_with_local_still_raises_the_removal_message(self) -> None:
        with pytest.raises(ValidationError, match="removed"):
            StageExecutorConfig.model_validate(
                {"backend": "local", "endpoint": "http://x"}
            )

    def test_non_dict_data_passes_through_the_before_validator(self) -> None:
        with pytest.raises(ValidationError):
            StageExecutorConfig.model_validate(5)


class TestStagePipelineConfigExtraForbid:
    """RFC 0005 A1 (dormant); extra='forbid' coverage added by #1200."""

    def test_defaults(self) -> None:
        pipeline = StagePipelineConfig()
        assert pipeline.stages == [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        assert pipeline.executors == {}

    def test_unknown_key_raises(self) -> None:
        with pytest.raises(ValidationError):
            StagePipelineConfig.model_validate({"bogus_field": "x"})


class TestClientConfigEffectiveLanes:
    def test_effective_lanes_empty_synthesizes_default(self, tmp_path: object) -> None:
        """ClientConfig with no lanes returns synthesized default lane."""
        config = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        lanes = config.effective_lanes
        assert len(lanes) == 1
        assert lanes[0].name == DEFAULT_LANE

    def test_effective_lanes_explicit_list_passed_through(
        self, tmp_path: object
    ) -> None:
        """ClientConfig with explicit lanes returns them unchanged."""
        explicit = [LaneConfig(name="fast"), LaneConfig(name="slow")]
        config = ClientConfig(
            name="test", workspace_path=Path("/dev/null"), lanes=explicit
        )
        lanes = config.effective_lanes
        assert len(lanes) == 2
        assert lanes[0].name == "fast"
        assert lanes[1].name == "slow"


class TestOrchestratorConfigCeilingMigration:
    """Migration of legacy per_client_max_parallel / default_max_parallel into
    per_client_ceiling / default_ceiling fields (#558)."""

    def test_legacy_per_client_max_parallel_lifted(self) -> None:
        """Legacy per_client_max_parallel is migrated into per_client_ceiling."""
        config = OrchestratorConfig(
            per_client_max_parallel={"my-client": 3},
            default_max_parallel=2,
        )
        assert config.per_client_ceiling == {"my-client": 3}
        assert config.default_ceiling == 2

    def test_new_fields_win_over_legacy(self) -> None:
        """When both new and legacy fields are present, new fields win."""
        config = OrchestratorConfig(
            per_client_ceiling={"my-client": 5},
            default_ceiling=4,
            per_client_max_parallel={"my-client": 3},
            default_max_parallel=2,
        )
        assert config.per_client_ceiling == {"my-client": 5}
        assert config.default_ceiling == 4

    def test_absent_legacy_keys_use_defaults(self) -> None:
        """Without legacy keys, new fields default to empty dict and 1."""
        config = OrchestratorConfig()
        assert config.per_client_ceiling == {}
        assert config.default_ceiling == 1


# --- SessionPurpose.ORCHESTRATE and WORKER_PURPOSES ---


def test_session_purpose_orchestrate_exists() -> None:
    """SessionPurpose.ORCHESTRATE has value 'orchestrate'."""
    purpose: str = SessionPurpose.ORCHESTRATE
    assert purpose == "orchestrate"
    assert SessionPurpose.ORCHESTRATE.value == "orchestrate"


def test_worker_purposes_excludes_orchestrate() -> None:
    """WORKER_PURPOSES tuple contains IMPL/IDEA/DEBT but not ORCHESTRATE."""
    from cw.models import WORKER_PURPOSES

    assert SessionPurpose.ORCHESTRATE not in WORKER_PURPOSES
    assert SessionPurpose.IMPL in WORKER_PURPOSES
    assert SessionPurpose.IDEA in WORKER_PURPOSES
    assert SessionPurpose.DEBT in WORKER_PURPOSES


def test_session_purpose_fix_exists() -> None:
    """SessionPurpose.FIX has value 'fix'."""
    purpose: str = SessionPurpose.FIX
    assert purpose == "fix"
    assert SessionPurpose.FIX.value == "fix"


def test_worker_purposes_excludes_fix() -> None:
    """WORKER_PURPOSES tuple contains IMPL/IDEA/DEBT but not FIX (#2017)."""
    from cw.models import WORKER_PURPOSES

    assert SessionPurpose.FIX not in WORKER_PURPOSES
    assert SessionPurpose.IMPL in WORKER_PURPOSES
    assert SessionPurpose.IDEA in WORKER_PURPOSES
    assert SessionPurpose.DEBT in WORKER_PURPOSES


def test_session_lane_defaults_to_none() -> None:
    """Session.lane defaults to None when not provided."""
    sess = Session(
        name="test/impl",
        client="test",
        purpose=SessionPurpose.IMPL,
        workspace_path=Path("/tmp"),
    )
    assert sess.lane is None


def test_session_surface_bound_at_defaults_none() -> None:
    """Session.surface_bound_at defaults to None (#3339): older rows and
    resumes carry no bind stamp, so no schema bump is needed."""
    sess = Session(
        name="test/impl",
        client="test",
        purpose=SessionPurpose.IMPL,
        workspace_path=Path("/tmp"),
    )
    assert sess.surface_bound_at is None


def test_session_lane_round_trips() -> None:
    """Session(lane='x') stores and returns the lane value."""
    sess = Session(
        name="test/impl",
        client="test",
        purpose=SessionPurpose.IMPL,
        workspace_path=Path("/tmp"),
        lane="my-lane",
    )
    assert sess.lane == "my-lane"


def test_session_last_result_source_defaults_none() -> None:
    """Session.last_result_source defaults to None (RFC 0012 S2, #1456)."""
    sess = Session(
        name="test/impl",
        client="test",
        purpose=SessionPurpose.IMPL,
        workspace_path=Path("/tmp"),
    )
    assert sess.last_result_source is None


def test_session_last_result_source_round_trips() -> None:
    """Session(last_result_source=...) survives a model_dump/model_validate
    round trip (mirrors TicketTask.stage_high_water's round-trip precedent)."""
    sess = Session(
        name="test/impl",
        client="test",
        purpose=SessionPurpose.IMPL,
        workspace_path=Path("/tmp"),
        last_result_source=LastResultSource.EMIT_CLI,
    )
    dumped = sess.model_dump(mode="json")
    restored = Session.model_validate(dumped)
    assert restored.last_result_source == LastResultSource.EMIT_CLI


class TestPrStateAndSchemaV8:
    """PR-state hydration model + schema/config surface (#929)."""

    def test_dev_queue_schema_version_is_current(self) -> None:
        assert DEV_QUEUE_SCHEMA_VERSION == 67

    def test_ticket_task_branch_defaults_none_on_a_pre_v49_blob(self) -> None:
        """#2948 (v49): a row persisted before the field existed loads unset,
        both alone and inside a store, so it resolves to prefix/ticket."""
        blob = {"ticket_id": "T-49", "client": "client-a"}
        assert TicketTask.model_validate(blob).branch is None
        store = DevQueueStore.model_validate({"schema_version": 48, "tasks": [blob]})
        assert store.tasks[0].branch is None

    def test_adopted_fields_default_on_a_pre_v50_blob(self) -> None:
        """#2943 (v50): a row persisted before adoption existed loads with no
        adopted PR, no pin and no settle marker, alone and inside a store --
        pydantic's defaults cover the missing keys (no migrate.py filler)."""
        blob = {"ticket_id": "T-50", "client": "client-a"}
        task = TicketTask.model_validate(blob)
        assert task.adopted_head_sha is None
        assert task.adopted_pr_url is None
        assert task.adopted_repin_due is False
        store = DevQueueStore.model_validate({"schema_version": 49, "tasks": [blob]})
        assert store.tasks[0].adopted_head_sha is None
        assert store.tasks[0].adopted_pr_url is None
        assert store.tasks[0].adopted_repin_due is False

    @pytest.mark.parametrize("sha", ["a" * 40, "0123456789abcdef" * 4])
    def test_adopted_head_sha_accepts_full_shas(self, sha: str) -> None:
        task = TicketTask.model_validate(
            {
                "ticket_id": "T-1",
                "client": "c",
                "branch": "dev/T-1",
                "adopted_head_sha": sha,
            }
        )
        assert task.adopted_head_sha == sha

    @pytest.mark.parametrize("sha", ["abc1234", "A" * 40, "", " ", "g" * 40])
    def test_adopted_head_sha_rejects_non_full_shas(self, sha: str) -> None:
        with pytest.raises(ValidationError, match="Invalid adopted_head_sha"):
            TicketTask.model_validate(
                {
                    "ticket_id": "T-1",
                    "client": "c",
                    "branch": "dev/T-1",
                    "adopted_head_sha": sha,
                }
            )

    def test_adopted_head_sha_requires_branch(self) -> None:
        with pytest.raises(ValidationError, match="an adopted pin needs its branch"):
            TicketTask.model_validate(
                {"ticket_id": "T-1", "client": "c", "adopted_head_sha": "a" * 40}
            )

    @pytest.mark.parametrize("branch", [None, "dev/T-1", "feature/a_b.c-d"])
    def test_ticket_task_branch_accepts_safe_names(self, branch: str | None) -> None:
        task = TicketTask.model_validate(
            {"ticket_id": "T-1", "client": "client-a", "branch": branch}
        )
        assert task.branch == branch

    @pytest.mark.parametrize(
        "branch",
        # '#', '@' and '+' are legal git refs but outside the charset: a
        # future writer must validate a PR head ref before persisting it, or
        # one bad row would brick load_dev_queue() (the #1129 hazard).
        ["", "a..b", "/x", "-x", "a b", "a;b", "a#b", "a@b", "a+b"],
    )
    def test_ticket_task_branch_rejects_unsafe_names(self, branch: str) -> None:
        with pytest.raises(ValidationError, match="Invalid branch"):
            TicketTask.model_validate(
                {"ticket_id": "T-1", "client": "client-a", "branch": branch}
            )

    def test_ticket_task_review_approval_fields_default_none(self) -> None:
        """#2767 (v48): a row with no review approval carries none of the
        three nullable fields, and a pre-v48 blob without them loads unset."""
        assert TicketTask(ticket_id="GEN-1", client="acme").review_approved_at is None
        blob = {"ticket_id": "T-48", "client": "client-a", "stage": "review"}
        task = TicketTask.model_validate(blob)
        assert task.review_approved_at is None
        assert task.review_approver_kind is None
        assert task.review_approved_sha is None

    def test_ticket_task_review_approver_kind_rejects_unknown(self) -> None:
        """Only ``operator`` and ``recipe`` are recorded approver kinds."""
        with pytest.raises(ValidationError):
            TicketTask.model_validate(
                {"ticket_id": "GEN-1", "client": "acme", "review_approver_kind": "bot"}
            )

    def test_ticket_task_old_row_without_codex_orphan_fields_defaults_none(
        self,
    ) -> None:
        """#2307 (v39): a row persisted before the codex-orphan link existed
        carries neither key, loads with both unset, and so is never picked up
        by the reconcile-tick re-evaluation sweep — exactly today's behavior.
        """
        blob = {
            "ticket_id": "T-38",
            "client": "client-a",
            "status": "blocked_on_user",
            "disposition": "codex_review_orphaned_at_boot",
        }
        task = TicketTask.model_validate(blob)
        assert task.codex_orphan_session_id is None
        assert task.codex_orphan_rescan_next_eligible_at is None

    def test_pr_state_defaults(self) -> None:
        state = PrState()
        assert state.state == "OPEN"
        assert state.ci_ok is True
        assert state.review_decision == ""
        assert state.attention_state is None
        assert state.merge_state_status == "UNKNOWN"
        assert state.failing_checks == []
        assert isinstance(state.hydrated_at, datetime)

    def test_ticket_task_pr_state_defaults_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.pr_state is None

    def test_ticket_task_carries_pr_state(self) -> None:
        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            pr_state=PrState(state="MERGED", attention_state="ready_to_approve"),
        )
        assert task.pr_state is not None
        assert task.pr_state.state == "MERGED"

    def test_config_pr_hydration_interval_default(self) -> None:
        assert OrchestratorConfig().pr_hydration_interval_seconds == 150


class TestStageHighWaterField:
    """TicketTask.stage_high_water (schema v21, GitHub #1361)."""

    def test_defaults_to_none(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c")
        assert task.stage_high_water is None

    def test_round_trip(self) -> None:
        task = TicketTask(ticket_id="T-1", client="c", stage_high_water=Stage.REVIEW)
        dumped = task.model_dump(mode="json")
        restored = TicketTask.model_validate(dumped)
        assert restored.stage_high_water == Stage.REVIEW

    def test_rejects_invalid_stage_string(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask.model_validate(
                {"ticket_id": "T-1", "client": "c", "stage_high_water": "not-a-stage"}
            )


class TestWatchedPrModel:
    """WatchedPr model + DevQueueStore.watched_prs field (GitHub #1154, RFC 0011 S2)."""

    def test_watched_pr_construct_all_fields(self) -> None:
        watched = WatchedPr(
            pr_url="https://github.com/acme/widgets/pull/42",
            repo="acme/widgets",
            pr_number=42,
            requester_login="alice",
            source="cli",
            status="active",
            pr_state=PrState(state="OPEN"),
        )
        assert watched.pr_url == "https://github.com/acme/widgets/pull/42"
        assert watched.repo == "acme/widgets"
        assert watched.pr_number == 42
        assert watched.requester_login == "alice"
        assert watched.source == "cli"
        assert watched.status == "active"
        assert watched.pr_state is not None
        assert watched.pr_state.state == "OPEN"

    def test_watched_pr_defaults(self) -> None:
        watched = WatchedPr(
            pr_url="https://github.com/acme/widgets/pull/7",
            repo="acme/widgets",
            pr_number=7,
            source="webhook",
        )
        assert watched.status == "active"
        assert watched.requester_login is None
        assert watched.pr_state is None
        assert isinstance(watched.requested_at, datetime)

    def test_watched_pr_client_defaults_none_for_preexisting_blob(self) -> None:
        """GitHub #1927: a persisted pre-#1927 blob has no ``client`` key.

        No DEV_QUEUE_SCHEMA_VERSION bump accompanies the field (settled A1),
        so backward parse compatibility is the load-bearing guarantee.
        """
        blob = {
            "pr_url": "https://github.com/acme/widgets/pull/9",
            "repo": "acme/widgets",
            "pr_number": 9,
            "source": "webhook",
            "status": "active",
        }
        watched = WatchedPr.model_validate(blob)
        assert watched.client is None

    def test_watched_pr_stale_dispatch_park_source_round_trips(self) -> None:
        watched = WatchedPr(
            pr_url="https://github.com/acme/widgets/pull/9",
            repo="acme/widgets",
            pr_number=9,
            client="acme",
            source="stale_dispatch_park",
        )
        restored = WatchedPr.model_validate(watched.model_dump(mode="json"))
        assert restored.source == "stale_dispatch_park"
        assert restored.client == "acme"

    def test_watched_pr_rejects_bad_source(self) -> None:
        with pytest.raises(ValidationError):
            WatchedPr(
                pr_url="https://github.com/acme/widgets/pull/7",
                repo="acme/widgets",
                pr_number=7,
                source="carrier-pigeon",  # type: ignore[arg-type]
            )

    def test_watched_pr_rejects_bad_status(self) -> None:
        with pytest.raises(ValidationError):
            WatchedPr(
                pr_url="https://github.com/acme/widgets/pull/7",
                repo="acme/widgets",
                pr_number=7,
                source="cli",
                status="paused",  # type: ignore[arg-type]
            )

    def test_dev_queue_store_watched_prs_default_empty(self) -> None:
        assert DevQueueStore().watched_prs == []


class TestOperatorSignoffGates:
    """RFC 0007 Phase 3 (W3) operator-signoff data model surface (#990)."""

    def test_queue_item_status_has_awaiting_operator_signoff(self) -> None:
        status: str = QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert status == "awaiting_operator_signoff"

    def test_occupied_lane_statuses_includes_signoff(self) -> None:
        from cw.models import OCCUPIED_LANE_STATUSES

        assert (
            frozenset(
                [
                    QueueItemStatus.RUNNING,
                    QueueItemStatus.BLOCKED_ON_USER,
                    QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
                ]
            )
            == OCCUPIED_LANE_STATUSES
        )

    def test_ticket_task_signoff_defaults_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.signoff is None

    def test_ticket_task_carries_signoff_operator(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme", signoff="operator")
        assert task.signoff == "operator"


class TestTerminalQueueStatuses:
    """GitHub #1692 review round 2 MUST_FIX: cw.reconcile._shared and
    cw.reconcile.review_recipes.auto_fix_ci each independently defined the
    identical {COMPLETED, FAILED, CANCELLED} frozenset literal. Both now
    alias this single cw.models constant -- these tests prove the shared
    identity, not just equal values, so the two modules cannot silently
    re-fork the definition later.
    """

    def test_terminal_queue_statuses_contents(self) -> None:
        assert (
            frozenset(
                [
                    QueueItemStatus.COMPLETED,
                    QueueItemStatus.FAILED,
                    QueueItemStatus.CANCELLED,
                ]
            )
            == TERMINAL_QUEUE_STATUSES
        )

    def test_reconcile_shared_aliases_canonical_constant(self) -> None:
        from cw.reconcile import _shared

        assert _shared._GENUINELY_TERMINAL_QUEUE_STATUSES is TERMINAL_QUEUE_STATUSES

    def test_auto_fix_ci_aliases_canonical_constant(self) -> None:
        from cw.reconcile.review_recipes import auto_fix_ci

        assert auto_fix_ci._REQUEUE_ELIGIBLE_STATUSES is TERMINAL_QUEUE_STATUSES

    def test_lane_config_signoff_defaults_none(self) -> None:
        from cw.models import LaneConfig

        assert LaneConfig(name="default").signoff is None

    def test_lane_config_carries_signoff_operator(self) -> None:
        from cw.models import LaneConfig

        lane = LaneConfig(name="default", signoff="operator")
        assert lane.signoff == "operator"

    def test_orchestrator_config_default_signoff_is_none(self) -> None:
        assert OrchestratorConfig().default_signoff == "none"

    def test_orchestrator_config_accepts_default_signoff_operator(self) -> None:
        assert OrchestratorConfig(default_signoff="operator").default_signoff == (
            "operator"
        )

    def test_orchestrator_config_rejects_invalid_default_signoff(self) -> None:
        import pydantic

        with pytest.raises(pydantic.ValidationError):
            OrchestratorConfig(default_signoff="bogus")  # type: ignore[arg-type]


class TestOccupiesLaneSlot:
    """occupies_lane_slot: OCCUPIED_LANE_STATUSES membership with the
    terminal_sibling carve-out (GitHub #2100)."""

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.RUNNING,
            QueueItemStatus.BLOCKED_ON_USER,
            QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        ],
    )
    def test_true_for_ordinary_occupied_status(self, status: QueueItemStatus) -> None:
        from cw.models import occupies_lane_slot

        task = TicketTask(ticket_id="GEN-1", client="acme", status=status)
        assert occupies_lane_slot(task) is True

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.PENDING,
            QueueItemStatus.COMPLETED,
            QueueItemStatus.FAILED,
            QueueItemStatus.CANCELLED,
        ],
    )
    def test_false_for_non_occupied_status(self, status: QueueItemStatus) -> None:
        from cw.models import occupies_lane_slot

        task = TicketTask(ticket_id="GEN-1", client="acme", status=status)
        assert occupies_lane_slot(task) is False

    def test_false_for_terminal_sibling_park(self) -> None:
        from cw.models import ReapReason, occupies_lane_slot

        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition=ReapReason.TERMINAL_SIBLING.value,
        )
        assert occupies_lane_slot(task) is False

    def test_true_for_blocked_on_user_with_other_disposition(self) -> None:
        """The carve-out is disposition-specific, not "any BLOCKED_ON_USER"."""
        from cw.models import occupies_lane_slot

        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="awaiting_operator",
        )
        assert occupies_lane_slot(task) is True

    def test_false_for_terminal_sibling_disposition_on_non_blocked_status(
        self,
    ) -> None:
        """The carve-out is scoped to BLOCKED_ON_USER; a non-occupied status
        with a stray terminal_sibling disposition is already False regardless."""
        from cw.models import ReapReason, occupies_lane_slot

        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            status=QueueItemStatus.PENDING,
            disposition=ReapReason.TERMINAL_SIBLING.value,
        )
        assert occupies_lane_slot(task) is False


def _parked(**overrides: object) -> TicketTask:
    """A BLOCKED_ON_USER ``plan_scope_drift`` row bound to ``sess-1``."""
    fields: dict[str, object] = {
        "ticket_id": "GEN-1",
        "client": "acme",
        "status": QueueItemStatus.BLOCKED_ON_USER,
        "blocked_reason": "plan_scope_drift",
        "session_id": "sess-1",
    }
    fields.update(overrides)
    return TicketTask.model_validate(fields)


class TestSettledParkedWorker:
    """The settled-worker carve-out of occupies_lane_slot (GitHub #3774, R4).

    A BLOCKED_ON_USER row frees its slot only when every session it names is
    terminal (or it names none) and it carries no unsettled claim.
    """

    @pytest.mark.parametrize(
        "status", [SessionStatus.COMPLETED, SessionStatus.TIMED_OUT]
    )
    def test_terminal_session_frees_the_slot(self, status: SessionStatus) -> None:
        from cw.models import occupies_lane_slot

        task = _parked()
        assert occupies_lane_slot(task, session_statuses={"sess-1": status}) is False

    @pytest.mark.parametrize(
        "status",
        [SessionStatus.ACTIVE, SessionStatus.IDLE, SessionStatus.BACKGROUNDED],
    )
    def test_live_session_holds_the_slot(self, status: SessionStatus) -> None:
        from cw.models import occupies_lane_slot

        task = _parked()
        assert occupies_lane_slot(task, session_statuses={"sess-1": status}) is True

    def test_session_absent_from_state_holds_the_slot(self) -> None:
        """A lost record cannot prove the worker is settled (fail closed)."""
        from cw.models import occupies_lane_slot

        task = _parked()
        assert occupies_lane_slot(task, session_statuses={}) is True

    def test_no_session_and_no_claim_frees_the_slot(self) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(session_id=None)
        assert occupies_lane_slot(task, session_statuses={}) is False

    def test_none_map_holds_the_slot(self) -> None:
        """``None`` is no evidence: the legacy fail-closed behaviour."""
        from cw.models import occupies_lane_slot

        task = _parked(session_id=None)
        assert occupies_lane_slot(task, session_statuses=None) is True
        assert occupies_lane_slot(task) is True

    def test_live_codex_orphan_session_holds_the_slot(self) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(session_id=None, codex_orphan_session_id="orphan-1")
        statuses = {"orphan-1": SessionStatus.ACTIVE}
        assert occupies_lane_slot(task, session_statuses=statuses) is True

    def test_terminal_codex_orphan_session_frees_the_slot(self) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(codex_orphan_session_id="orphan-1")
        statuses = {
            "sess-1": SessionStatus.COMPLETED,
            "orphan-1": SessionStatus.COMPLETED,
        }
        assert occupies_lane_slot(task, session_statuses=statuses) is False

    def test_live_fix_dispatch_session_holds_the_slot(self) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(fix_dispatch_session_id="fix-1")
        statuses = {
            "sess-1": SessionStatus.COMPLETED,
            "fix-1": SessionStatus.ACTIVE,
        }
        assert occupies_lane_slot(task, session_statuses=statuses) is True

    def test_fix_dispatch_launched_worker_holds_the_slot(self) -> None:
        """An unsettled claim holds even when every named session is terminal."""
        from cw.models import occupies_lane_slot

        task = _parked(
            fix_dispatch_launched_worker=LaunchedFixWorker(
                surface_ref="fix-ref", launched_at=datetime(2026, 11, 19, tzinfo=UTC)
            )
        )
        statuses = {"sess-1": SessionStatus.COMPLETED}
        assert occupies_lane_slot(task, session_statuses=statuses) is True

    def test_launch_marker_holds_the_slot(self) -> None:
        from cw.models import LaunchMarker, occupies_lane_slot

        task = _parked(launch_marker=LaunchMarker(pid=4242, start_time_ns=1))
        statuses = {"sess-1": SessionStatus.COMPLETED}
        assert occupies_lane_slot(task, session_statuses=statuses) is True

    def test_hook_context_conflict_session_is_not_a_claim(self) -> None:
        """D4 pin: the conflict pointer names ANOTHER session, not this row's worker."""
        from cw.models import occupies_lane_slot

        task = _parked(hook_context_conflict_session_id="other-1")
        statuses = {
            "sess-1": SessionStatus.COMPLETED,
            "other-1": SessionStatus.ACTIVE,
        }
        assert occupies_lane_slot(task, session_statuses=statuses) is False

    def test_terminal_sibling_freed_regardless_of_the_map(self) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(disposition=ReapReason.TERMINAL_SIBLING.value)
        statuses = {"sess-1": SessionStatus.ACTIVE}
        assert occupies_lane_slot(task, session_statuses=statuses) is False

    def test_id_bearing_dependency_hold_freed_regardless_of_the_map(self) -> None:
        from cw.models import occupies_lane_slot
        from cw.models.enums import DEPENDENCY_HOLD_DISPOSITION

        task = _parked(disposition=DEPENDENCY_HOLD_DISPOSITION, blocked_on_pr=42)
        statuses = {"sess-1": SessionStatus.ACTIVE}
        assert occupies_lane_slot(task, session_statuses=statuses) is False

    @pytest.mark.parametrize(
        "status",
        [QueueItemStatus.RUNNING, QueueItemStatus.AWAITING_OPERATOR_SIGNOFF],
    )
    def test_non_parked_occupied_status_holds_with_terminal_session(
        self, status: QueueItemStatus
    ) -> None:
        from cw.models import occupies_lane_slot

        task = _parked(status=status)
        statuses = {"sess-1": SessionStatus.COMPLETED}
        assert occupies_lane_slot(task, session_statuses=statuses) is True

    def test_session_statuses_by_id_maps_id_to_status(self) -> None:
        from cw.models.session import session_statuses_by_id

        sessions = [
            _make_daemon_session(id="a", status=SessionStatus.ACTIVE),
            _make_daemon_session(id="b", status=SessionStatus.COMPLETED),
        ]
        assert session_statuses_by_id(sessions) == {
            "a": SessionStatus.ACTIVE,
            "b": SessionStatus.COMPLETED,
        }
        assert session_statuses_by_id([]) == {}

    def test_session_statuses_by_id_is_not_re_exported(self) -> None:
        import cw.models

        assert "session_statuses_by_id" not in cw.models.__all__


class TestCodexFixLoopEnabledGate:
    """Lane-scoped codex_fix_loop_enabled with client/global fallback (#1553)."""

    def test_lane_config_codex_fix_loop_enabled_defaults_none(self) -> None:
        assert LaneConfig(name="default").codex_fix_loop_enabled is None

    def test_lane_config_carries_codex_fix_loop_enabled_true(self) -> None:
        lane = LaneConfig(name="default", codex_fix_loop_enabled=True)
        assert lane.codex_fix_loop_enabled is True

    def test_lane_config_carries_codex_fix_loop_enabled_false(self) -> None:
        lane = LaneConfig(name="default", codex_fix_loop_enabled=False)
        assert lane.codex_fix_loop_enabled is False

    def test_orchestrator_config_default_codex_fix_loop_enabled_is_false(self) -> None:
        assert OrchestratorConfig().default_codex_fix_loop_enabled is False

    def test_orchestrator_config_accepts_default_codex_fix_loop_enabled_true(
        self,
    ) -> None:
        assert (
            OrchestratorConfig(
                default_codex_fix_loop_enabled=True
            ).default_codex_fix_loop_enabled
            is True
        )


class TestCodexFixLoopStallCycles:
    """#2633: divergence stall count, ``ge=1`` globally and per lane."""

    def test_global_default_is_one_and_zero_is_rejected(self) -> None:
        assert OrchestratorConfig().codex_fix_loop_stall_cycles == 1
        with pytest.raises(ValidationError):
            OrchestratorConfig(codex_fix_loop_stall_cycles=0)

    def test_lane_override_defaults_none_and_rejects_zero(self) -> None:
        assert LaneConfig(name="fast").codex_fix_loop_stall_cycles is None
        with pytest.raises(ValidationError):
            LaneConfig(name="fast", codex_fix_loop_stall_cycles=0)


class TestCodexFixLoopGrowthGuard:
    """#2633: in-file growth budget (``ge=1``) and its default-on switch."""

    def test_budget_default_is_forty_and_zero_is_rejected(self) -> None:
        assert OrchestratorConfig().codex_fix_loop_growth_budget_lines == 40
        with pytest.raises(ValidationError):
            OrchestratorConfig(codex_fix_loop_growth_budget_lines=0)

    def test_guard_switch_defaults_on(self) -> None:
        assert OrchestratorConfig().codex_fix_loop_growth_guard_enabled is True

    def test_cumulative_budget_default_is_forty_and_zero_is_rejected(self) -> None:
        """#2648: the loop-wide budget mirrors the per-cycle one."""
        config = OrchestratorConfig()
        assert config.codex_fix_loop_cumulative_growth_budget_lines == 40
        with pytest.raises(ValidationError):
            OrchestratorConfig(codex_fix_loop_cumulative_growth_budget_lines=0)


class TestCodexClaimSuppressionGate:
    """Lane-scoped codex claim-match suppression tier (#2210, ADR-0016)."""

    def test_orchestrator_master_switch_defaults_false(self) -> None:
        assert OrchestratorConfig().codex_claim_suppression_enabled is False

    def test_lane_config_codex_review_tiers_defaults_none(self) -> None:
        assert LaneConfig(name="x").codex_review_tiers is None

    def test_explicit_none_passes_the_key_validator(self) -> None:
        # An explicit null in YAML reaches the validator, unlike the default.
        assert LaneConfig(name="x", codex_review_tiers=None).codex_review_tiers is None

    @pytest.mark.parametrize("enabled", [True, False])
    def test_lane_accepts_the_recognised_key(self, enabled: bool) -> None:
        lane = LaneConfig(name="x", codex_review_tiers={"claim_suppression": enabled})
        assert lane.codex_review_tiers == {"claim_suppression": enabled}

    def test_typo_key_raises_naming_the_recognised_keys(self) -> None:
        import pydantic

        with pytest.raises(pydantic.ValidationError, match="claim_suppression"):
            LaneConfig(name="x", codex_review_tiers={"claim_supression": True})

    def test_orchestrator_master_switch_round_trips(self) -> None:
        config = OrchestratorConfig.model_validate(
            {"codex_claim_suppression_enabled": True}
        )
        assert config.codex_claim_suppression_enabled is True


class TestLaneAttemptCeiling:
    """Lane-scoped attempt_ceiling with global fallback (#1751).

    Tri-state field: ``None`` = lane sets no override (defer to
    ``OrchestratorConfig.global_attempt_ceiling``), ``False`` = lane explicitly
    disables the ceiling, positive ``int`` = lane override value.
    """

    def test_lane_config_attempt_ceiling_defaults_none(self) -> None:
        assert LaneConfig(name="default").attempt_ceiling is None

    def test_lane_config_accepts_positive_int_override(self) -> None:
        assert LaneConfig(name="x", attempt_ceiling=25).attempt_ceiling == 25

    def test_lane_config_accepts_false_to_disable(self) -> None:
        assert LaneConfig(name="x", attempt_ceiling=False).attempt_ceiling is False

    def test_lane_config_rejects_zero_ceiling(self) -> None:
        """Raw ``0`` would silently smart-union-collapse to ``False`` (disable)."""
        import pydantic

        with pytest.raises(pydantic.ValidationError):
            LaneConfig(name="x", attempt_ceiling=0)

    def test_lane_config_rejects_negative_ceiling(self) -> None:
        import pydantic

        with pytest.raises(pydantic.ValidationError):
            LaneConfig(name="x", attempt_ceiling=-1)

    def test_lane_config_rejects_true_ceiling(self) -> None:
        """Raw ``True`` would silently smart-union-collapse to a ceiling of 1."""
        import pydantic

        with pytest.raises(pydantic.ValidationError):
            LaneConfig(name="x", attempt_ceiling=True)


class TestConsecutiveSkipLatches:
    """RFC 0007 Phase 4 (W2) + #974: consecutive-skip attention latches."""

    def test_orchestrator_config_freshness_block_threshold_default(self) -> None:
        assert OrchestratorConfig().freshness_block_attention_threshold == 5

    def test_client_concurrency_override_freshness_blocks_defaults_zero(self) -> None:
        from cw.models import ClientConcurrencyOverride

        assert ClientConcurrencyOverride().consecutive_freshness_blocks == 0

    def test_session_consecutive_salvage_skips_defaults_zero(self) -> None:
        session = Session(
            name="acme/impl",
            client="acme",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/tmp/acme"),
        )
        assert session.consecutive_salvage_skips == 0

    def test_session_consecutive_park_vetoes_defaults_zero(self) -> None:
        session = Session(
            name="acme/impl",
            client="acme",
            purpose=SessionPurpose.IMPL,
            workspace_path=Path("/tmp/acme"),
        )
        assert session.consecutive_park_vetoes == 0


class TestDispatchStaleNotifyFields:
    """#1875: the dispatch-loop staleness watchdog's debounce + interval fields.

    Mirrors the ``lane_starved_notify_*`` pair (#1630) they are modelled on:
    a per-client persisted ``next_eligible_at`` stamp plus a fixed
    interval-minutes knob on ``OrchestratorConfig``.
    """

    def test_client_override_stale_notify_stamp_defaults_none(self) -> None:
        from cw.models import ClientConcurrencyOverride

        assert (
            ClientConcurrencyOverride().dispatch_stale_notify_next_eligible_at is None
        )

    def test_client_override_stale_notify_stamp_round_trips(self) -> None:
        from cw.models import ClientConcurrencyOverride

        stamp = datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC)
        override = ClientConcurrencyOverride(
            dispatch_stale_notify_next_eligible_at=stamp
        )
        restored = ClientConcurrencyOverride.model_validate_json(
            override.model_dump_json()
        )
        assert restored.dispatch_stale_notify_next_eligible_at == stamp

    def test_orchestrator_config_stale_notify_interval_default(self) -> None:
        assert OrchestratorConfig().dispatch_stale_notify_interval_minutes == 15

    def test_orchestrator_config_stale_notify_interval_round_trips(self) -> None:
        config = OrchestratorConfig(dispatch_stale_notify_interval_minutes=45)
        restored = OrchestratorConfig.model_validate_json(config.model_dump_json())
        assert restored.dispatch_stale_notify_interval_minutes == 45


class TestInboxPruneThresholds:
    """Issue #856: OrchestratorConfig defaults for the inbox-size doctor check."""

    def test_orchestrator_config_default_inbox_size_warn_bytes(self) -> None:
        assert OrchestratorConfig().inbox_size_warn_bytes == 5_000_000

    def test_orchestrator_config_default_inbox_line_count_warn(self) -> None:
        assert OrchestratorConfig().inbox_line_count_warn == 15_000


class TestSessionsSizeWarnThreshold:
    """Issue #1999: OrchestratorConfig default for the sessions-size doctor check."""

    def test_orchestrator_config_default_sessions_size_warn_bytes(self) -> None:
        assert OrchestratorConfig().sessions_size_warn_bytes == 15_000_000


class TestSessionsAutoPruneConfig:
    """#2965: OrchestratorConfig fields for the automatic sessions prune."""

    def test_defaults(self) -> None:
        config = OrchestratorConfig()
        assert config.sessions_auto_prune_enabled is True
        assert config.sessions_auto_prune_age_days == 30
        assert config.sessions_auto_prune_max_per_run == 500
        assert config.sessions_auto_prune_interval_minutes == 60

    @pytest.mark.parametrize(
        "field",
        [
            "sessions_auto_prune_age_days",
            "sessions_auto_prune_max_per_run",
            "sessions_auto_prune_interval_minutes",
        ],
    )
    def test_numeric_fields_reject_zero_and_accept_one(self, field: str) -> None:
        with pytest.raises(ValidationError):
            OrchestratorConfig.model_validate({field: 0})
        assert getattr(OrchestratorConfig.model_validate({field: 1}), field) == 1

    def test_round_trips(self) -> None:
        config = OrchestratorConfig(
            sessions_auto_prune_enabled=False,
            sessions_auto_prune_age_days=7,
            sessions_auto_prune_max_per_run=10,
            sessions_auto_prune_interval_minutes=5,
        )
        restored = OrchestratorConfig.model_validate_json(config.model_dump_json())
        assert restored == config


class TestEventArchiveRetentionConfig:
    """#4026: OrchestratorConfig field for the event-archive retention sweep."""

    def test_default_is_thirty_days(self) -> None:
        assert OrchestratorConfig().event_archive_retention_days == 30

    def test_zero_is_accepted_and_negative_rejected(self) -> None:
        config = OrchestratorConfig.model_validate({"event_archive_retention_days": 0})
        assert config.event_archive_retention_days == 0
        with pytest.raises(ValidationError):
            OrchestratorConfig.model_validate({"event_archive_retention_days": -1})


class TestEventInboxAutoPruneDefaults:
    """#1980: OrchestratorConfig defaults for the event-inbox auto-prune trigger."""

    def test_orchestrator_config_default_event_inbox_auto_prune_enabled(self) -> None:
        assert OrchestratorConfig().event_inbox_auto_prune_enabled is True

    def test_orchestrator_config_default_event_inbox_retention_bytes(self) -> None:
        assert OrchestratorConfig().event_inbox_retention_bytes == 5_000_000

    def test_orchestrator_config_default_event_inbox_retention_count(self) -> None:
        assert OrchestratorConfig().event_inbox_retention_count == 2000


class TestEventInboxRetentionRatioValidator:
    """#1980 review: warn (never fail) when retention_bytes can't hold
    retention_count events, so auto-prune can't thrash on every append."""

    def test_warns_when_bytes_below_plausible_footprint(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            OrchestratorConfig(
                event_inbox_retention_bytes=50, event_inbox_retention_count=3
            )
        assert any("event_inbox_retention_bytes" in r.message for r in caplog.records)

    def test_no_warning_for_default_config(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            OrchestratorConfig()
        assert not [
            r for r in caplog.records if "event_inbox_retention_bytes" in r.message
        ]

    def test_no_warning_when_auto_prune_disabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            OrchestratorConfig(
                event_inbox_auto_prune_enabled=False,
                event_inbox_retention_bytes=50,
                event_inbox_retention_count=3,
            )
        assert not [
            r for r in caplog.records if "event_inbox_retention_bytes" in r.message
        ]


class TestOperatorChannelForward:
    """RFC 0008 W3 (#1002): operator-attention forward-set config surface."""

    def test_default_event_types_match_rfc_defaults(self) -> None:
        from cw.models import OperatorChannelForward

        forward = OperatorChannelForward()
        assert forward.event_types == frozenset(
            {
                OrchestratorEventType.TASK_TRANSITION,
                OrchestratorEventType.TASK_DELETED,
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
                OrchestratorEventType.PR_REGISTERED,
                OrchestratorEventType.PR_CI_FAILED,
                OrchestratorEventType.PR_REVIEW_RECEIVED,
                OrchestratorEventType.PR_MERGEABLE,
                OrchestratorEventType.PR_MERGED,
                OrchestratorEventType.SESSION_LIVENESS_CHANGED,
                OrchestratorEventType.OPERATOR_ESCALATION,
                OrchestratorEventType.TICKET_APPROVAL_FAILED,
                OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
                OrchestratorEventType.GATE_AUTO_APPROVE_HELD,
                OrchestratorEventType.PR_ACTION_TAKEN,
                OrchestratorEventType.PR_ACTION_FAILED,
                OrchestratorEventType.SSH_KEY_GATE_BYPASSED,
                OrchestratorEventType.DISK_PRESSURE_GATE_BYPASSED,
                OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
                OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED,
                # RFC 0019 O3 (#3707): REVIEW_VERDICT_COMMENT_UNVERIFIED is
                # historical and deliberately absent from the default set.
                # RFC 0019 T2 (#3712): REVIEW_OPERATOR_CONTEXT_UNDELIVERED is
                # historical and TICKET_SNAPSHOT_DEGRADED is deliberately absent.
                OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT,
                # #3706 (RFC 0019 O2): outbox attention signals; the
                # delivered audit record is deliberately absent.
                OrchestratorEventType.OUTBOX_ENTRY_UNVERIFIED,
                OrchestratorEventType.OUTBOX_ENTRY_SKIPPED,
                OrchestratorEventType.OUTBOX_ENTRY_PENDING,
                # #3976: every type the attention watch pages on.
                OrchestratorEventType.SESSION_TIMED_OUT,
                OrchestratorEventType.SESSION_REAP_PROPOSED,
                OrchestratorEventType.SESSION_STAGE_TIMED_OUT_RETRIED,
                OrchestratorEventType.SESSION_PHANTOM_REVERTED,
            }
        )

    def test_default_task_transition_statuses(self) -> None:
        from cw.models import OperatorChannelForward

        forward = OperatorChannelForward()
        assert forward.task_transition_statuses == frozenset(
            {
                QueueItemStatus.BLOCKED_ON_USER,
                QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
                QueueItemStatus.COMPLETED,
                QueueItemStatus.FAILED,
                QueueItemStatus.CANCELLED,
            }
        )

    def test_default_liveness_min_bucket_is_stale_30m(self) -> None:
        from cw.models import LivenessBucket, OperatorChannelForward

        assert OperatorChannelForward().liveness_min_bucket == LivenessBucket.STALE_30M

    def test_rejects_invalid_event_type(self) -> None:
        import pydantic

        from cw.models import OperatorChannelForward

        with pytest.raises(pydantic.ValidationError):
            OperatorChannelForward(event_types=frozenset({"bogus.event"}))  # type: ignore[arg-type]

    def test_rejects_invalid_task_transition_status(self) -> None:
        import pydantic

        from cw.models import OperatorChannelForward

        with pytest.raises(pydantic.ValidationError):
            OperatorChannelForward(
                task_transition_statuses=frozenset({"bogus_status"})  # type: ignore[arg-type]
            )

    def test_rejects_invalid_liveness_min_bucket(self) -> None:
        import pydantic

        from cw.models import OperatorChannelForward

        with pytest.raises(pydantic.ValidationError):
            OperatorChannelForward(liveness_min_bucket="bogus_bucket")  # type: ignore[arg-type]

    def test_unknown_key_raises(self) -> None:
        """extra='forbid' rejects an unrecognized top-level key (#1200)."""
        from cw.models import OperatorChannelForward

        with pytest.raises(ValidationError):
            OperatorChannelForward.model_validate({"bogus_field": "x"})

    def test_override_narrows_event_types(self) -> None:
        from cw.models import OperatorChannelForward

        forward = OperatorChannelForward(
            event_types=frozenset({OrchestratorEventType.TASK_DELETED})
        )
        assert forward.event_types == frozenset({OrchestratorEventType.TASK_DELETED})

    def test_override_widens_task_transition_statuses(self) -> None:
        from cw.models import OperatorChannelForward

        forward = OperatorChannelForward(
            task_transition_statuses=frozenset(
                {QueueItemStatus.PENDING, QueueItemStatus.RUNNING}
            )
        )
        assert QueueItemStatus.PENDING in forward.task_transition_statuses
        assert QueueItemStatus.RUNNING in forward.task_transition_statuses

    def test_orchestrator_config_operator_channel_forward_default(self) -> None:
        from cw.models import OperatorChannelForward

        assert OrchestratorConfig().operator_channel_forward == OperatorChannelForward()

    def test_orchestrator_config_accepts_operator_channel_forward_override(
        self,
    ) -> None:
        from cw.models import OperatorChannelForward

        cfg = OrchestratorConfig(
            operator_channel_forward=OperatorChannelForward(
                event_types=frozenset({OrchestratorEventType.TASK_DELETED})
            )
        )
        assert cfg.operator_channel_forward.event_types == frozenset(
            {OrchestratorEventType.TASK_DELETED}
        )

    def test_config_reference_operator_channel_forward_event_types_match_default(
        self,
    ) -> None:
        """Drift guard (#1597 Item C): CONFIG_REFERENCE.md's documented
        operator_channel_forward.event_types example must equal
        _DEFAULT_OPERATOR_EVENT_TYPES. The doc is prose and cannot import/derive
        from the constant, so this asserts equality instead of relying on eyeball
        review to catch drift (mirrors
        test_salvage_terminal_statuses_constant_is_single_source_of_truth,
        tests/test_reconcile_shared_sentinels.py:1341).
        """
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        doc = (
            Path(__file__).resolve().parent.parent / "config" / "CONFIG_REFERENCE.md"
        ).read_text(encoding="utf-8")
        parsed = yaml_fence_containing(doc, "operator_channel_forward")
        documented = set(parsed["operator_channel_forward"]["event_types"])
        canonical = {e.value for e in _DEFAULT_OPERATOR_EVENT_TYPES}
        assert documented == canonical, (
            "CONFIG_REFERENCE.md's operator_channel_forward.event_types example "
            f"drifted from _DEFAULT_OPERATOR_EVENT_TYPES. doc has "
            f"{sorted(documented)}, constant has {sorted(canonical)}"
        )


class TestConciergeAndEscalationModelSurface:
    """RFC 0008 capstone (#1015): concierge + durable-escalation model surface."""

    def test_ticket_task_escalation_fields_default_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.escalation_parked_at is None
        assert task.escalation_fired_at is None

    def test_ticket_task_carries_escalation_fields(self) -> None:
        parked_at = datetime.now(UTC)
        fired_at = datetime.now(UTC)
        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            escalation_parked_at=parked_at,
            escalation_fired_at=fired_at,
        )
        assert task.escalation_parked_at == parked_at
        assert task.escalation_fired_at == fired_at

    def test_ticket_task_escalate_merge_block_fired_at_defaults_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.escalate_merge_block_fired_at is None

    def test_ticket_task_carries_escalate_merge_block_fired_at(self) -> None:
        stamp = datetime.now(UTC)
        task = TicketTask(
            ticket_id="GEN-1", client="acme", escalate_merge_block_fired_at=stamp
        )
        assert task.escalate_merge_block_fired_at == stamp

    def test_orchestrator_event_type_includes_concierge_recovered(self) -> None:
        event_type: str = OrchestratorEventType.CONCIERGE_RECOVERED
        assert event_type == "concierge.recovered"

    def test_orchestrator_event_type_includes_operator_escalation(self) -> None:
        event_type: str = OrchestratorEventType.OPERATOR_ESCALATION
        assert event_type == "operator.escalation"

    def test_operator_escalation_in_default_forward_set(self) -> None:
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.OPERATOR_ESCALATION in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    def test_concierge_recovered_not_in_default_forward_set(self) -> None:
        """CONCIERGE_RECOVERED is audit-trail only — deliberately NOT forwarded
        to the operator channel by default (Q3)."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.CONCIERGE_RECOVERED
            not in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    def test_orchestrator_event_type_includes_session_result_emitted(self) -> None:
        event_type: str = OrchestratorEventType.SESSION_RESULT_EMITTED
        assert event_type == "session.result_emitted"

    def test_session_result_emitted_not_in_default_forward_set(self) -> None:
        """SESSION_RESULT_EMITTED is audit-trail only — deliberately NOT
        forwarded to the operator channel by default (#2439)."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.SESSION_RESULT_EMITTED
            not in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    def test_orchestrator_config_concierge_enabled_defaults_false(self) -> None:
        assert OrchestratorConfig().concierge_enabled is False

    def test_orchestrator_config_concierge_enabled_accepts_true(self) -> None:
        assert OrchestratorConfig(concierge_enabled=True).concierge_enabled is True

    def test_orchestrator_config_concierge_recoveries_defaults_empty(self) -> None:
        assert OrchestratorConfig().concierge_recoveries == {}

    def test_orchestrator_config_concierge_recoveries_accepts_overrides(self) -> None:
        cfg = OrchestratorConfig(concierge_recoveries={"false_park_requeue": False})
        assert cfg.concierge_recoveries == {"false_park_requeue": False}

    def test_orchestrator_config_concierge_recoveries_rejects_unknown_key(
        self,
    ) -> None:
        """A typo'd recipe key must fail loud, not silently no-op (Q7)."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="unrecognized recipe key"):
            OrchestratorConfig(concierge_recoveries={"flase_park_requeue": True})

    # -- RFC 0009 gate-recipe automation surface (#1065) ---------------------

    def test_orchestrator_event_type_includes_gate_auto_approved(self) -> None:
        event_type: str = OrchestratorEventType.GATE_AUTO_APPROVED
        assert event_type == "gate.auto_approved"

    def test_gate_auto_approved_not_in_default_forward_set(self) -> None:
        """GATE_AUTO_APPROVED is audit-only by default (since v1.63.0), like
        CONCIERGE_RECOVERED: the recipes are on by default and release Large
        gates whose only reason was size, so forwarding each release would
        page the operator for exactly the noise the recipes remove."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.GATE_AUTO_APPROVED
            not in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    def test_orchestrator_event_type_includes_gate_auto_approve_failed(self) -> None:
        event_type: str = OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
        assert event_type == "gate.auto_approve_failed"

    def test_gate_auto_approve_failed_in_default_forward_set(self) -> None:
        """GATE_AUTO_APPROVE_FAILED IS forwarded by default: the failed row
        stays parked with its page suppressed, so this is how the operator
        learns a person is needed."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
            in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    # -- RFC 0011 A3 proactive finalize hold (#1160) -------------------------

    def test_orchestrator_event_type_includes_gate_auto_approve_held(self) -> None:
        event_type: str = OrchestratorEventType.GATE_AUTO_APPROVE_HELD
        assert event_type == "gate.auto_approve_held"

    def test_gate_auto_approve_held_in_default_forward_set(self) -> None:
        """GATE_AUTO_APPROVE_HELD IS forwarded by default: the A3 force hold
        declined the automatic approve, so the row needs a person."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert (
            OrchestratorEventType.GATE_AUTO_APPROVE_HELD
            in _DEFAULT_OPERATOR_EVENT_TYPES
        )

    # -- RFC 0010 P2 review-recipe act-phase surface (#1097) -----------------

    def test_orchestrator_event_type_includes_pr_action_taken(self) -> None:
        event_type: str = OrchestratorEventType.PR_ACTION_TAKEN
        assert event_type == "pr.action_taken"

    def test_orchestrator_event_type_includes_pr_action_failed(self) -> None:
        event_type: str = OrchestratorEventType.PR_ACTION_FAILED
        assert event_type == "pr.action_failed"

    def test_pr_action_taken_in_default_forward_set(self) -> None:
        """PR_ACTION_TAKEN IS forwarded by default: a review recipe dispatching
        an /address-review action with no human in the loop is
        operator-attention-worthy."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert OrchestratorEventType.PR_ACTION_TAKEN in _DEFAULT_OPERATOR_EVENT_TYPES

    def test_pr_action_failed_in_default_forward_set(self) -> None:
        """PR_ACTION_FAILED IS forwarded by default: it corrects a
        PR_ACTION_TAKEN whose subsequent dispatch failed, so it forwards
        alongside (same rationale as the gate pair)."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert OrchestratorEventType.PR_ACTION_FAILED in _DEFAULT_OPERATOR_EVENT_TYPES

    def test_orchestrator_config_shipped_red_signal_enabled_defaults_true(
        self,
    ) -> None:
        """#2945: the red-shipped-PR sweep is on by default."""
        assert OrchestratorConfig().shipped_red_signal_enabled is True

    def test_orchestrator_config_shipped_red_signal_enabled_accepts_false(
        self,
    ) -> None:
        cfg = OrchestratorConfig(shipped_red_signal_enabled=False)
        assert cfg.shipped_red_signal_enabled is False
        round_trip = OrchestratorConfig.model_validate(cfg.model_dump())
        assert round_trip.shipped_red_signal_enabled is False

    def test_orchestrator_config_review_debt_close_enabled_defaults_true(
        self,
    ) -> None:
        """#3044: the review-debt close sweep is on by default."""
        assert OrchestratorConfig().review_debt_close_enabled is True

    def test_orchestrator_config_review_debt_close_enabled_accepts_false(
        self,
    ) -> None:
        cfg = OrchestratorConfig(review_debt_close_enabled=False)
        assert cfg.review_debt_close_enabled is False
        round_trip = OrchestratorConfig.model_validate(cfg.model_dump())
        assert round_trip.review_debt_close_enabled is False

    def test_review_debt_close_events_are_not_operator_defaults(self) -> None:
        """#3044: the next sweep retries, so neither event pages by default."""
        from cw.models import _DEFAULT_OPERATOR_EVENT_TYPES

        assert OrchestratorEventType.REVIEW_DEBT_CLOSED not in (
            _DEFAULT_OPERATOR_EVENT_TYPES
        )
        assert OrchestratorEventType.REVIEW_DEBT_CLOSE_FAILED not in (
            _DEFAULT_OPERATOR_EVENT_TYPES
        )

    def test_orchestrator_config_gate_recipes_enabled_defaults_true(self) -> None:
        """Size alone never pages the operator: the recipes are on by default."""
        assert OrchestratorConfig().gate_recipes_enabled is True

    def test_orchestrator_config_gate_recipes_enabled_accepts_false(self) -> None:
        cfg = OrchestratorConfig(gate_recipes_enabled=False)
        assert cfg.gate_recipes_enabled is False

    # -- GitHub #2135 abandoned-exit park master switch ----------------------

    def test_orchestrator_config_park_on_abandoned_exit_defaults_false(self) -> None:
        """The park ships dark: the flip is an operator action (#2135)."""
        assert OrchestratorConfig().park_on_abandoned_exit_enabled is False

    def test_orchestrator_config_park_on_abandoned_exit_accepts_true(self) -> None:
        cfg = OrchestratorConfig(park_on_abandoned_exit_enabled=True)
        assert cfg.park_on_abandoned_exit_enabled is True

    # -- GitHub #1437 ssh_key_gate operator escape hatch ---------------------

    def test_orchestrator_config_ssh_key_gate_enabled_defaults_true(self) -> None:
        assert OrchestratorConfig().ssh_key_gate_enabled is True

    def test_orchestrator_config_ssh_key_gate_enabled_accepts_false(self) -> None:
        cfg = OrchestratorConfig(ssh_key_gate_enabled=False)
        assert cfg.ssh_key_gate_enabled is False

    # -- GitHub #2396 occupancy_gate operator escape hatch --------------------

    def test_orchestrator_config_occupancy_gate_enabled_defaults_true(self) -> None:
        assert OrchestratorConfig().occupancy_gate_enabled is True

    def test_orchestrator_config_occupancy_gate_enabled_accepts_false(self) -> None:
        cfg = OrchestratorConfig(occupancy_gate_enabled=False)
        assert cfg.occupancy_gate_enabled is False


class TestReviewRecipeKeyValidation:
    """RFC 0010 P4 (#1099): the review_recipes recognized-key set gains three
    new recipe names; an unrecognized key still fails loud on both models."""

    def test_ticket_task_accepts_all_review_recipe_names(self) -> None:
        recipes = {
            "address_review": True,
            "auto_fix_ci": True,
            "request_reviewer": False,
            "escalate_merge_block": True,
        }
        task = TicketTask(ticket_id="X", client="acme", review_recipes=recipes)
        assert task.review_recipes == recipes

    def test_lane_config_accepts_all_review_recipe_names(self) -> None:
        recipes = {
            "auto_fix_ci": True,
            "request_reviewer": True,
            "escalate_merge_block": False,
        }
        lane = LaneConfig(name="default", review_recipes=recipes)
        assert lane.review_recipes == recipes

    def test_unrecognized_review_recipe_key_still_rejected(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            TicketTask(ticket_id="X", client="acme", review_recipes={"bogus": True})
        with pytest.raises(ValidationError):
            LaneConfig(name="default", review_recipes={"bogus": True})

    def test_repair_changelog_conflict_key_is_recognized(self) -> None:
        """#2771: the new recipe key loads on both models; a typo still fails."""
        from pydantic import ValidationError

        recipes = {"repair_changelog_conflict": True}
        task = TicketTask(ticket_id="X", client="acme", review_recipes=recipes)
        lane = LaneConfig(name="default", review_recipes=recipes)
        assert task.review_recipes == recipes
        assert lane.review_recipes == recipes
        with pytest.raises(ValidationError, match="unrecognized recipe key"):
            LaneConfig(
                name="default", review_recipes={"repair_changelog_conflct": True}
            )

    def test_repair_mechanical_conflict_key_recognized(self) -> None:
        """#2917: the new recipe key loads on both models; a typo still fails."""
        recipes = {"repair_mechanical_conflict": False}
        task = TicketTask(ticket_id="X", client="acme", review_recipes=recipes)
        lane = LaneConfig(name="default", review_recipes=recipes)
        assert task.review_recipes == recipes
        assert lane.review_recipes == recipes
        with pytest.raises(ValidationError, match="unrecognized recipe key"):
            TicketTask(
                ticket_id="X",
                client="acme",
                review_recipes={"repair_mechanical_conflct": True},
            )


_MECHANICAL_ENTRY: dict[str, object] = {
    "paths": ["migrations/**", "max_migration.txt"],
    "repair_command": ["scripts/rechain.sh", "--fix"],
    "verify_command": ["scripts/check_single_head.sh"],
}


class TestMechanicalConflictRepairConfig:
    """#2917: the per-client mechanical_conflict_repair entry and its bounds."""

    def _client(self, **entry: object) -> ClientConfig:
        return ClientConfig.model_validate(
            {
                "name": "acme",
                "workspace_path": Path("/dev/null"),
                "mechanical_conflict_repair": {**_MECHANICAL_ENTRY, **entry},
            }
        )

    def test_defaults_to_none(self) -> None:
        client = ClientConfig(name="acme", workspace_path=Path("/dev/null"))

        assert client.mechanical_conflict_repair is None

    def test_timeouts_default(self) -> None:
        entry = self._client().mechanical_conflict_repair

        assert entry is not None
        assert entry.repair_timeout_seconds == 300
        assert entry.verify_timeout_seconds == 120

    def test_round_trip_through_load_effective_clients(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.config import load_effective_clients
        from tests._clients_yaml import ClientSpec, write_clients_yaml

        entry = {**_MECHANICAL_ENTRY, "repair_timeout_seconds": 45}
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_config_dir,
                extra={"mechanical_conflict_repair": entry},
            )
        )

        loaded = load_effective_clients()["acme"].mechanical_conflict_repair

        assert loaded is not None
        assert loaded.paths == ["migrations/**", "max_migration.txt"]
        assert loaded.repair_command == ["scripts/rechain.sh", "--fix"]
        assert loaded.verify_command == ["scripts/check_single_head.sh"]
        assert loaded.repair_timeout_seconds == 45

    @pytest.mark.parametrize(
        "paths",
        [
            pytest.param([], id="empty-list"),
            pytest.param([""], id="empty-entry"),
            pytest.param(["/etc/passwd"], id="absolute"),
            pytest.param(["migrations/../src/**"], id="dotdot"),
            pytest.param(["migrations/./x"], id="dot-segment"),
            pytest.param(["./migrations/**"], id="leading-dot-slash"),
            pytest.param(["migrations\\x"], id="backslash"),
            pytest.param(["migrations/"], id="trailing-slash"),
        ],
    )
    def test_bad_paths_rejected(self, paths: list[str]) -> None:
        with pytest.raises(ValidationError):
            self._client(paths=paths)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            pytest.param("repair_command", [], id="empty-argv"),
            pytest.param("repair_command", [""], id="empty-argv0"),
            pytest.param("verify_command", "scripts/x.sh", id="string-not-list"),
            pytest.param("verify_command", ["x", "a\0b"], id="nul"),
            pytest.param("verify_command", ["x", ""], id="empty-arg"),
        ],
    )
    def test_bad_commands_rejected(self, field: str, value: object) -> None:
        with pytest.raises(ValidationError):
            self._client(**{field: value})

    @pytest.mark.parametrize("seconds", [0, 601])
    @pytest.mark.parametrize(
        "field", ["repair_timeout_seconds", "verify_timeout_seconds"]
    )
    def test_timeout_bounds(self, field: str, seconds: int) -> None:
        with pytest.raises(ValidationError):
            self._client(**{field: seconds})

    def test_unknown_sub_key_rejected(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            self._client(timeout_seconds=30)

    def test_verify_command_is_required(self) -> None:
        entry = {k: v for k, v in _MECHANICAL_ENTRY.items() if k != "verify_command"}

        with pytest.raises(ValidationError):
            ClientConfig.model_validate(
                {
                    "name": "acme",
                    "workspace_path": Path("/dev/null"),
                    "mechanical_conflict_repair": entry,
                }
            )


class TestTicketIdValidation:
    """GitHub issue #1129: TicketTask.ticket_id is validated at construction
    to prevent argv/URL-injection via a malformed ticket id (e.g. a leading
    dash, an embedded '/', or a '..' path-confusion sequence)."""

    @pytest.mark.parametrize(
        "ticket_id", ["GEN-100", "1129", "ABC-1", "my.ticket_id-2"]
    )
    def test_ticket_task_accepts_typical_ticket_ids(self, ticket_id: str) -> None:
        task = TicketTask(ticket_id=ticket_id, client="acme")
        assert task.ticket_id == ticket_id

    def test_ticket_task_accepts_empty_ticket_id(self) -> None:
        """Regression guard: reconcile/local.py's LOCAL DAEMON harvest path
        constructs TicketTask(ticket_id="", ...) as a "no associated ticket"
        sentinel -- the empty string must remain exempt from format checks."""
        task = TicketTask(ticket_id="", client="acme")
        assert task.ticket_id == ""

    @pytest.mark.parametrize("ticket_id", ["redact-api#1", "dev-workspace#20"])
    def test_ticket_task_accepts_cross_repo_hash_ids(self, ticket_id: str) -> None:
        """`repo#N` is a real tracker id shape in production use.

        #1129 outlawed it, which bricked load_dev_queue() for every client the
        moment one such row was on disk. '#' is legal in a git ref name and is
        inert in argv (subprocess takes a list, no shell); its one genuine
        hazard is as a URL fragment in a `gh api` path segment, which is now
        handled by percent-encoding at that sink (cw.gh) rather than by
        outlawing the id here.
        """
        task = TicketTask(ticket_id=ticket_id, client="acme")
        assert task.ticket_id == ticket_id

    def test_ticket_task_rejects_slash(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id="foo/bar", client="acme")

    def test_ticket_task_rejects_leading_dash(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id="-rm-rf", client="acme")

    def test_ticket_task_rejects_leading_whitespace(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id=" GEN-1", client="acme")

    def test_ticket_task_rejects_embedded_newline(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id="GEN-1\n--flag", client="acme")

    @pytest.mark.parametrize("ticket_id", ["1..2", "../../etc"])
    def test_ticket_task_rejects_dot_dot_sequence(self, ticket_id: str) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id=ticket_id, client="acme")

    def test_ticket_task_rejects_ticket_id_starting_with_dot(self) -> None:
        with pytest.raises(ValidationError):
            TicketTask(ticket_id=".hidden", client="acme")

    def test_ticket_task_ticket_id_error_message_is_clear(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            TicketTask(ticket_id="foo/bar", client="acme")
        message = str(exc_info.value)
        assert "foo/bar" in message


class TestOrchestratorConfigDisallowedMcpTools:
    """Config-driven --disallowed-tools mechanism (replaces the #726
    hard-coded, tracker-gated Linear MCP disallow) — cw.spawn.
    build_disallowed_tools_arg reads this field."""

    def test_default_is_empty_list(self) -> None:
        assert OrchestratorConfig().disallowed_mcp_tools == []

    def test_round_trips_configured_patterns(self) -> None:
        config = OrchestratorConfig(
            disallowed_mcp_tools=["mcp__plugin_linear_linear__*"]
        )
        assert config.disallowed_mcp_tools == ["mcp__plugin_linear_linear__*"]

    def test_rejects_blank_entry(self) -> None:
        with pytest.raises(ValidationError):
            OrchestratorConfig(disallowed_mcp_tools=["  "])

    def test_rejects_comma_bearing_entry(self) -> None:
        # A comma would split into two patterns at build_disallowed_tools_arg's
        # comma-join — reject it fail-loud rather than silently reinterpret.
        with pytest.raises(ValidationError):
            OrchestratorConfig(disallowed_mcp_tools=["mcp__a__*,mcp__b__*"])

    def test_model_validate_from_dict(self) -> None:
        config = OrchestratorConfig.model_validate(
            {"disallowed_mcp_tools": ["mcp__plugin_linear_linear__*", "mcp__foo__*"]}
        )
        assert config.disallowed_mcp_tools == [
            "mcp__plugin_linear_linear__*",
            "mcp__foo__*",
        ]


class TestPackageExportCompleteness:
    """Guards that the cw.models package re-exports its full public surface.

    The models.py -> cw/models/ package split (#1320) must preserve every
    ``from cw.models import X`` call site unchanged. This asserts ``__all__``
    equals the exhaustive top-level surface (the historical 49 names, plus
    #1730's ``HOOK_CONTEXT_RELATIVE_PATH`` = 50, plus #1646's three
    ``AGENT_SPAWN_*`` stamp keys = 53, plus #1646's own review-fix-loop
    addition of ``extract_unresolved_spawn_count`` = 54, plus #2100's
    ``occupies_lane_slot`` = 55, plus #2102's two ``PLAN_*_FINGERPRINT_KEY``
    wire keys = 57, plus #2135's ``PARK_ON_ABANDONED_EXIT_KEY``,
    ``PARK_COMMENT_MARKER_KEY``, ``ParkCommentMarker`` and
    ``read_park_comment_marker`` = 61, plus #2337's two scope-drift wire keys
    = 63, plus #2205's ``MUST_FIX_OVERRIDE_KEY`` and ``MustFixOverride`` = 65,
    plus #2369's ``LocalLivenessBackend`` = 66, plus #2470's
    ``WORKER_TMPDIR_RELATIVE_PATH`` and two ``DEFAULT_DISK_PRESSURE_MIN_FREE_
    INODE*`` defaults = 69, plus #2389's ``CodexHarvestOutcome`` and the six
    ``codex_legacy_recovery`` marker names = 76, later additions = 93, plus
    #2590's ``LaunchedFixWorker`` = 94, plus #2715's
    ``AGENT_SPAWN_SESSION_ID_KEY`` = 95, plus this change's
    ``ReviewFeedback`` = 96, later additions, then #2615's
    ``LaunchMarker``) — hardcoded here, NOT
    re-derived from the package, so a dropped or renamed export is a
    falsifiable failure rather than a tautology. A deliberate addition updates
    this set in the same commit.
    """

    def test_all_matches_full_surface(self) -> None:
        from cw import models

        expected = {
            "AGENT_SPAWN_LAST_STAMPED_AT_KEY",
            "AGENT_SPAWN_SESSION_ID_KEY",
            "AGENT_SPAWN_STAMP_KEY",
            "AGENT_SPAWN_UNRESOLVED_COUNT_KEY",
            "BASH_TOOL_NAME",
            "CLAUDE_NATIVE_BACKEND",
            "CODEX_BACKEND",
            "CODEX_LEGACY_RECOVERY_SCHEMA_VERSION",
            "CONTEXT_JSON_RELATIVE_PATH",
            "CW_STATE_SCHEMA_VERSION",
            "ClientConcurrencyOverride",
            "ClientConfig",
            "CodexHarvestOutcome",
            "CodexLegacyDisposition",
            "CodexLegacyRecoveryMarker",
            "CompletionReason",
            "ConcurrencyOverrides",
            "CwState",
            "DEFAULT_AUTO_PURPOSES",
            "DEFAULT_DISK_PRESSURE_MIN_FREE_GB",
            "DEFAULT_DISK_PRESSURE_MIN_FREE_INODES",
            "DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION",
            "DEFAULT_GLOBAL_ATTEMPT_CEILING",
            "DEFAULT_LANE",
            "DEFAULT_LOCAL_LIVENESS_BACKEND",
            "DEFAULT_STAGE",
            "DEV_QUEUE_SCHEMA_VERSION",
            "DevQueueStore",
            "DispatchPlan",
            "DispatchSkipReason",
            "EventHookRegistry",
            "FocusEntry",
            "HOOK_CONTEXT_RELATIVE_PATH",
            "HookRule",
            "MONITOR_TOOL_NAME",
            "MUST_FIX_OVERRIDE_KEY",
            "MustFixOverride",
            "LaneConcurrencyOverride",
            "LaneConfig",
            "LastResultSource",
            "LaunchedFixWorker",
            "LaunchMarker",
            "LegacyRecoveryStatus",
            "LivenessBucket",
            "LocalLivenessBackend",
            "LocalLivenessHandle",
            "OCCUPIED_LANE_STATUSES",
            "OPENCODE_BACKEND",
            "OperatorChannelForward",
            "OrchestratorConfig",
            "OrchestratorEvent",
            "OrchestratorEventType",
            "Outcome",
            "PARK_COMMENT_MARKER_KEY",
            "PARK_ON_ABANDONED_EXIT_KEY",
            "ParkCommentMarker",
            "PLAN_APPROVED_FINGERPRINT_KEY",
            "PLAN_DRAFT_FINGERPRINT_KEY",
            "PLAN_PROMOTED_KEY",
            "SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY",
            "SCOPE_DRIFT_APPROVED_HEAD_KEY",
            "STAGED_EMIT_RESULT_KEY",
            "PendingFixDispatch",
            "ReviewEngineAllow",
            "PendingOutcome",
            "PrState",
            "ShippedRedEpisode",
            "QueueItemStatus",
            "ReapPolicy",
            "ReapReason",
            "ReasoningEffort",
            "WorkerEffort",
            "SandboxMode",
            "ReviewFeedback",
            "Session",
            "SessionInboxMessage",
            "SessionOrigin",
            "SessionPurpose",
            "SessionStatus",
            "Stage",
            "StageExecutorConfig",
            "StagePipelineConfig",
            "TERMINAL_QUEUE_STATUSES",
            "TERMINAL_SESSION_STATUSES",
            "TicketTask",
            "UnresolvedEntry",
            "UsageLimitAct",
            "WORKER_PURPOSES",
            "WORKER_TMPDIR_RELATIVE_PATH",
            "WatchedPr",
            "_DEFAULT_OPERATOR_EVENT_TYPES",
            "_DEFAULT_OPERATOR_TASK_TRANSITION_STATUSES",
            "_SAFE_TICKET_ID",
            "_USAGE_LIMIT_BACKOFF_SECONDS",
            "_validate_gate_recipe_keys",
            "_validate_review_recipe_keys",
            "counts_toward_client_ceiling",
            "extract_unresolved_spawn_count",
            "new_session_id",
            "occupies_lane_slot",
            "read_park_comment_marker",
            "resolve_base_branch",
            "resolve_feature_branch",
        }
        assert set(models.__all__) == expected


class TestWorkerTmpdirAndInodeDefaults:
    """#2470: per-worktree TMPDIR constant + inode-pressure config defaults."""

    def test_worker_tmpdir_relative_path(self) -> None:
        from cw.models import WORKER_TMPDIR_RELATIVE_PATH

        assert Path(".cw", "tmp") == WORKER_TMPDIR_RELATIVE_PATH

    def test_min_free_inodes_default(self) -> None:
        from cw.models import DEFAULT_DISK_PRESSURE_MIN_FREE_INODES

        assert DEFAULT_DISK_PRESSURE_MIN_FREE_INODES == 50_000
        assert (
            OrchestratorConfig().disk_pressure_min_free_inodes
            == DEFAULT_DISK_PRESSURE_MIN_FREE_INODES
        )

    def test_min_free_inode_fraction_default(self) -> None:
        from cw.models import DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION

        assert DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION == 0.05
        assert (
            OrchestratorConfig().disk_pressure_min_free_inode_fraction
            == DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION
        )


class TestExtractUnresolvedSpawnCount:
    """#1646 review fix: the one shared count-extraction rule both the
    write-side hook reader (``cw.cli.agent_spawn_stamp._unresolved_count``)
    and the read-side phantom-sweep reader
    (``cw.reconcile._shared._read_unresolved_subagent_spawn``) now delegate
    to, so the two layers cannot independently drift onto different
    validation rules for the same on-disk ``agent_spawn_stamp`` shape.
    """

    @pytest.mark.parametrize(
        ("context", "expected"),
        [
            ({"agent_spawn_stamp": {"unresolved_count": 2}}, 2),
            ({"agent_spawn_stamp": {"unresolved_count": 0}}, 0),
            ({}, 0),
            ({"agent_spawn_stamp": "not-a-dict"}, 0),
            ({"agent_spawn_stamp": {}}, 0),
            ({"agent_spawn_stamp": {"unresolved_count": True}}, 0),
            ({"agent_spawn_stamp": {"unresolved_count": "1"}}, 0),
            ({"agent_spawn_stamp": {"unresolved_count": None}}, 0),
        ],
    )
    def test_extract_unresolved_spawn_count(
        self, context: dict[str, object], expected: int
    ) -> None:
        from cw.models import extract_unresolved_spawn_count

        assert extract_unresolved_spawn_count(context) == expected


class TestPendingFixDispatch:
    """The v34 durable fix-loop handoff surface (#2017 R21.4)."""

    def test_both_fields_default_to_none(self) -> None:
        task = TicketTask(ticket_id="2017", client="acme")

        assert task.pending_fix_dispatch is None
        assert task.fix_dispatch_session_id is None

    def test_round_trips_through_serialization(self) -> None:
        """The prompt text itself must survive the dev-queue round trip: it IS
        the action list, not a pointer to one a worktree teardown could orphan.
        """
        task = TicketTask(
            ticket_id="2017",
            client="acme",
            pending_fix_dispatch=PendingFixDispatch(
                prompt="fix the MUST_FIX items\n",
                label="fix-2017",
                cycle=1,
                requested_by_session_id="review-sess",
                requested_at=datetime(2026, 8, 26, tzinfo=UTC),
            ),
            fix_dispatch_session_id="fix-sess",
        )

        restored = TicketTask.model_validate(task.model_dump(mode="json"))

        assert restored.pending_fix_dispatch is not None
        assert restored.pending_fix_dispatch.prompt == "fix the MUST_FIX items\n"
        assert restored.pending_fix_dispatch.label == "fix-2017"
        assert restored.pending_fix_dispatch.cycle == 1
        assert restored.pending_fix_dispatch.requested_by_session_id == "review-sess"
        assert restored.pending_fix_dispatch.requested_at == datetime(
            2026, 8, 26, tzinfo=UTC
        )
        assert restored.fix_dispatch_session_id == "fix-sess"


class TestParkCommentMarker:
    """The worker-recorded park marker (GitHub #2135).

    The Stop hook's fallback evidence that a headless worker posted its park
    comment and was taking that exit. Validated by cw code on the way in, so a
    malformed marker can only mean a hand edit or corruption -- and is treated
    as an absent marker, silently.
    """

    _POSTED_AT = datetime(2026, 1, 1, 0, 3, tzinfo=UTC)

    def _marker(self, **overrides: object) -> object:
        from cw.models import ParkCommentMarker

        fields: dict[str, object] = {
            "ticket_id": "940",
            "stage": Stage.IMPL,
            "session_id": "sess940g",
            "posted_at": self._POSTED_AT,
        }
        fields.update(overrides)
        return ParkCommentMarker.model_validate(fields)

    def test_park_comment_marker_round_trips_through_the_reader(self) -> None:
        from cw.models import (
            PARK_COMMENT_MARKER_KEY,
            ParkCommentMarker,
            read_park_comment_marker,
        )

        marker = self._marker()
        assert isinstance(marker, ParkCommentMarker)
        context = {PARK_COMMENT_MARKER_KEY: marker.model_dump(mode="json")}

        assert read_park_comment_marker(context) == marker

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({}, id="absent-key"),
            pytest.param({"park_comment_marker": None}, id="none"),
            pytest.param({"park_comment_marker": "nope"}, id="not-a-dict"),
            pytest.param({"park_comment_marker": []}, id="list"),
            pytest.param(
                {
                    "park_comment_marker": {
                        "stage": "impl",
                        "session_id": "sess940g",
                        "posted_at": "2026-01-01T00:03:00+00:00",
                    }
                },
                id="missing-ticket-id",
            ),
            pytest.param(
                {
                    "park_comment_marker": {
                        "ticket_id": "940",
                        "stage": "impl",
                        "session_id": "sess940g",
                        "posted_at": "2026-01-01T00:03:00",
                    }
                },
                id="naive-posted-at",
            ),
            pytest.param(
                {
                    "park_comment_marker": {
                        "ticket_id": "940",
                        "stage": "nonsense",
                        "session_id": "sess940g",
                        "posted_at": "2026-01-01T00:03:00+00:00",
                    }
                },
                id="unknown-stage",
            ),
            pytest.param(
                {
                    "park_comment_marker": {
                        "ticket_id": "",
                        "stage": "impl",
                        "session_id": "sess940g",
                        "posted_at": "2026-01-01T00:03:00+00:00",
                    }
                },
                id="empty-ticket-id",
            ),
            pytest.param(
                {
                    "park_comment_marker": {
                        "ticket_id": "940",
                        "stage": "impl",
                        "session_id": "",
                        "posted_at": "2026-01-01T00:03:00+00:00",
                    }
                },
                id="empty-session-id",
            ),
            pytest.param(
                {
                    "park_comment_marker": {
                        "ticket_id": "940",
                        "stage": "impl",
                        "session_id": "sess940g",
                        "posted_at": "2026-01-01T00:03:00+00:00",
                        "attempt": 2,
                    }
                },
                id="extra-field",
            ),
        ],
    )
    def test_read_park_comment_marker_is_none_for_a_malformed_marker(
        self, payload: dict[str, object], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A malformed marker is an absent marker -- silently, with no log."""
        from cw.models import read_park_comment_marker

        with caplog.at_level(logging.DEBUG):
            assert read_park_comment_marker(payload) is None
        assert caplog.records == []

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            pytest.param({}, True, id="all-match"),
            pytest.param({"session_id": "other"}, False, id="session-differs"),
            pytest.param({"ticket_id": "999"}, False, id="ticket-differs"),
            pytest.param({"stage": Stage.REVIEW}, False, id="stage-differs"),
        ],
    )
    def test_covers_is_true_only_when_session_ticket_and_stage_all_match(
        self, overrides: dict[str, object], expected: bool
    ) -> None:
        from cw.models import ParkCommentMarker

        marker = self._marker(**overrides)
        assert isinstance(marker, ParkCommentMarker)
        assert (
            marker.covers(session_id="sess940g", ticket_id="940", stage=Stage.IMPL)
            is expected
        )

    def test_covers_ignores_posted_at(self) -> None:
        """posted_at is audit-only: it never participates in coverage (#2135 B4)."""
        from cw.models import ParkCommentMarker

        ancient = self._marker(posted_at=datetime(2000, 1, 1, tzinfo=UTC))
        future = self._marker(posted_at=datetime(2099, 1, 1, tzinfo=UTC))
        assert isinstance(ancient, ParkCommentMarker)
        assert isinstance(future, ParkCommentMarker)

        for marker in (ancient, future):
            assert marker.covers(
                session_id="sess940g", ticket_id="940", stage=Stage.IMPL
            )

    def test_park_on_abandoned_exit_key_is_exported_from_cw_models(self) -> None:
        """One home for the config key: cw.models, imported by reconcile (#2135)."""
        from cw.models import PARK_ON_ABANDONED_EXIT_KEY

        assert PARK_ON_ABANDONED_EXIT_KEY == "park_on_abandoned_exit"

    def test_validator_error_text_lists_the_key_constant(self) -> None:
        from pydantic import ValidationError

        from cw.models import PARK_ON_ABANDONED_EXIT_KEY

        with pytest.raises(ValidationError) as excinfo:
            TicketTask(
                ticket_id="X", client="acme", park_on_abandoned_exit={"bogus": True}
            )

        assert f"{sorted([PARK_ON_ABANDONED_EXIT_KEY])}" in str(excinfo.value)


class TestMustFixOverrideField:
    """v42 (#2205): the operator's codex MUST_FIX override on the row."""

    def _override(self) -> MustFixOverride:
        return MustFixOverride(
            actor="octocat",
            reason="shipping; follow-up filed as #9999",
            reviewed_sha="0123abcd" * 5,
            finding_ids=[("src/a.py", "bug here"), ("src/b.py", "leak")],
            recorded_at=datetime(2026, 9, 25, 12, 0, tzinfo=UTC),
        )

    def test_field_defaults_none(self) -> None:
        assert TicketTask(ticket_id="GEN-1", client="acme").must_fix_override is None

    def test_key_names_the_field(self) -> None:
        assert MUST_FIX_OVERRIDE_KEY == "must_fix_override"
        assert MUST_FIX_OVERRIDE_KEY in TicketTask.model_fields

    def test_model_round_trips_through_json_mode_dump(self) -> None:
        override = self._override()
        dumped = override.model_dump(mode="json")
        assert dumped["finding_ids"] == [
            ["src/a.py", "bug here"],
            ["src/b.py", "leak"],
        ]
        assert MustFixOverride.model_validate(dumped) == override

    def test_field_round_trips_on_the_row(self) -> None:
        task = TicketTask(
            ticket_id="GEN-1", client="acme", must_fix_override=self._override()
        )
        restored = TicketTask.model_validate_json(task.model_dump_json())
        assert restored.must_fix_override == self._override()

    def test_previous_schema_version_row_loads_with_field_defaulted(self) -> None:
        """A pre-v42 row carries no key and loads with the field None -- no
        migration filler exists for it (the v13/v38/v40 precedent)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        raw: dict[str, object] = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION - 1,
            "tasks": [
                {
                    "ticket_id": "GEN-2205",
                    "client": "acme",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "stage": "review",
                    "blocked_reason": "codex_must_fix_findings",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        assert store.tasks[0].must_fix_override is None


class TestOperatorResolutionsField:
    """v46 (#2702): the row's append-only ``cw dev-queue resolve`` ledger."""

    def _resolution(self, round_: int = 1) -> OperatorResolution:
        return OperatorResolution(
            text="1. Use the row.",
            recorded_at=datetime(2026, 10, 16, 8, 0, tzinfo=UTC),
            actor="octocat",
            round=round_,
        )

    def test_key_names_the_field(self) -> None:
        assert OPERATOR_RESOLUTIONS_KEY == "operator_resolutions"
        assert OPERATOR_RESOLUTIONS_KEY in TicketTask.model_fields

    def test_field_defaults_empty(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.operator_resolutions == []

    def test_model_round_trips_through_json_mode_dump(self) -> None:
        resolution = self._resolution()
        dumped = resolution.model_dump(mode="json")
        assert dumped == {
            "text": "1. Use the row.",
            "recorded_at": "2026-10-16T08:00:00Z",
            "actor": "octocat",
            "round": 1,
        }
        assert OperatorResolution.model_validate(dumped) == resolution

    def test_round_zero_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            self._resolution(round_=0)

    def test_previous_schema_version_row_loads_with_empty_list(self) -> None:
        """A pre-v46 row carries no key and loads with ``[]`` -- no migration
        filler exists for it (the v42/v44/v45 precedent)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        raw: dict[str, object] = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION - 1,
            "tasks": [
                {
                    "ticket_id": "GEN-2702",
                    "client": "acme",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "stage": "plan",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        assert store.tasks[0].operator_resolutions == []


class TestOperatorConstraintsField:
    """v52 (#2964): the row's append-only ``cw review constrain`` list."""

    def _constraint(
        self, round_: int = 1, text: str = "Do not add `foo_bar`."
    ) -> OperatorConstraint:
        return OperatorConstraint(
            text=text,
            recorded_at=datetime(2026, 11, 5, 9, 30, tzinfo=UTC),
            actor="octocat",
            round=round_,
        )

    def test_field_is_declared_after_operator_resolutions(self) -> None:
        names = list(TicketTask.model_fields)
        assert "operator_constraints" in names
        assert names.index("operator_constraints") == (
            names.index("operator_resolutions") + 1
        )

    def test_field_defaults_empty(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.operator_constraints == []

    def test_model_round_trips_through_json_mode_dump(self) -> None:
        constraint = self._constraint()
        dumped = constraint.model_dump(mode="json")
        assert dumped == {
            "text": "Do not add `foo_bar`.",
            "recorded_at": "2026-11-05T09:30:00Z",
            "actor": "octocat",
            "round": 1,
            "kind": "operator",
        }
        assert OperatorConstraint.model_validate(dumped) == constraint

    def test_row_round_trips_with_entries(self) -> None:
        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            operator_constraints=[self._constraint()],
        )
        restored = TicketTask.model_validate_json(task.model_dump_json())
        assert restored.operator_constraints == [self._constraint()]

    def test_round_zero_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            self._constraint(round_=0)

    def test_previous_schema_version_row_loads_with_empty_list(self) -> None:
        """A pre-v52 row carries no key and loads with ``[]`` (no filler)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        raw: dict[str, object] = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION - 1,
            "tasks": [
                {
                    "ticket_id": "GEN-2964",
                    "client": "acme",
                    "priority": 0,
                    "status": "pending",
                    "stage": "review",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        assert store.tasks[0].operator_constraints == []

    def test_render_empty_list_is_empty_string(self) -> None:
        assert render_constraint_entries([]) == ""

    def test_render_entries_in_order_joined_by_a_blank_line(self) -> None:
        rendered = render_constraint_entries(
            [self._constraint(), self._constraint(2, "No new lock files.")]
        )
        assert rendered == (
            "### Constraint 1 (recorded 2026-11-05T09:30:00Z by octocat)\n"
            "Do not add `foo_bar`.\n\n"
            "### Constraint 2 (recorded 2026-11-05T09:30:00Z by octocat)\n"
            "No new lock files."
        )


class TestConstraintKind:
    """#2984: the provenance label on a row constraint entry."""

    def test_pre_change_blob_loads_as_operator_kind(self) -> None:
        blob = {
            "text": "Do not add `foo_bar`.",
            "recorded_at": "2026-11-05T09:30:00Z",
            "actor": "octocat",
            "round": 1,
        }
        assert OperatorConstraint.model_validate(blob).kind == "operator"

    @pytest.mark.parametrize(
        "kind", ["operator", "adopted_assumption", "non_goal", "plan_decision"]
    )
    def test_kind_round_trips_through_json_mode_dump(self, kind: str) -> None:
        entry = _make_constraint("x", kind=kind)
        dumped = entry.model_dump(mode="json")
        assert dumped["kind"] == kind
        assert OperatorConstraint.model_validate(dumped) == entry

    def test_invalid_kind_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _make_constraint("x", kind="reviewer")

    def test_operator_render_is_byte_identical(self) -> None:
        rendered = render_constraint_entries(
            [_make_constraint("Do not add `foo_bar`."), _make_constraint("B", round_=2)]
        )
        assert rendered == (
            "### Constraint 1 (recorded 2026-11-05T12:00:00Z by octocat)\n"
            "Do not add `foo_bar`.\n\n"
            "### Constraint 2 (recorded 2026-11-05T12:00:00Z by octocat)\nB"
        )

    def test_split_partitions_operator_from_plan_in_order(self) -> None:
        op1 = _make_constraint("op one")
        plan1 = _make_constraint("assume", kind="adopted_assumption", round_=2)
        op2 = _make_constraint("op two", round_=3)
        plan2 = _make_constraint("not this", kind="non_goal", round_=4)
        assert split_constraints([op1, plan1, op2, plan2]) == (
            [op1, op2],
            [plan1, plan2],
        )
        assert split_constraints([]) == ([], [])

    def test_render_decided_groups_by_kind_with_labels(self) -> None:
        entries = [
            _make_constraint("decided D", kind="plan_decision", round_=1),
            _make_constraint("not X", kind="non_goal", round_=2),
            _make_constraint("assume A", kind="adopted_assumption", round_=3),
            _make_constraint("not Y", kind="non_goal", round_=4),
        ]
        assert render_decided_entries(entries) == (
            "### Decided adopted assumption 3 (from the approved plan, recorded"
            " 2026-11-05T12:00:00Z)\nassume A\n\n"
            "### Decided non-goal 2 (from the approved plan, recorded"
            " 2026-11-05T12:00:00Z)\nnot X\n\n"
            "### Decided non-goal 4 (from the approved plan, recorded"
            " 2026-11-05T12:00:00Z)\nnot Y\n\n"
            "### Decided plan decision 1 (from the approved plan, recorded"
            " 2026-11-05T12:00:00Z)\ndecided D"
        )

    def test_render_decided_empty_is_empty_string(self) -> None:
        assert render_decided_entries([]) == ""

    def test_plan_actor_label(self) -> None:
        assert PLAN_ACTOR == "plan"


class TestGateBlockField:
    """v47 (#2717): the row's consecutive gate-block backoff record."""

    def _record(self, count: int = 1) -> GateBlockBackoff:
        return GateBlockBackoff(
            count=count,
            fingerprint="merge_gate_blocked|prior_pipeline_pr_open|88|impl|abc",
            until=datetime(2026, 7, 16, 12, 1, tzinfo=UTC),
        )

    def test_field_is_declared(self) -> None:
        assert "gate_block" in TicketTask.model_fields

    def test_field_defaults_none(self) -> None:
        assert TicketTask(ticket_id="GEN-1", client="acme").gate_block is None

    def test_model_round_trips_through_json_mode_dump(self) -> None:
        record = self._record(count=3)
        dumped = record.model_dump(mode="json")
        assert dumped == {
            "count": 3,
            "fingerprint": "merge_gate_blocked|prior_pipeline_pr_open|88|impl|abc",
            "until": "2026-07-16T12:01:00Z",
        }
        assert GateBlockBackoff.model_validate(dumped) == record

    def test_count_zero_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            self._record(count=0)

    def test_previous_schema_version_row_loads_with_none(self) -> None:
        """A pre-v47 row carries no key and loads with ``None`` -- no migration
        filler exists for it (the v42/v44/v45/v46 precedent)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        raw: dict[str, object] = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION - 1,
            "tasks": [
                {
                    "ticket_id": "GEN-2717",
                    "client": "acme",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "stage": "impl",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        assert store.tasks[0].gate_block is None


class TestClaimedAtField:
    """v44 (#2591): the instant the row was last claimed to RUNNING."""

    def test_field_defaults_none(self) -> None:
        assert TicketTask(ticket_id="GEN-1", client="acme").claimed_at is None

    def test_field_round_trips_on_the_row(self) -> None:
        claimed = datetime(2026, 10, 7, 9, 0, tzinfo=UTC)
        task = TicketTask(ticket_id="GEN-1", client="acme", claimed_at=claimed)

        restored = TicketTask.model_validate_json(task.model_dump_json())

        assert restored.claimed_at == claimed


class TestLaunchedFixWorkerField:
    """v45 (#2590): the fix-loop row's launched-but-unconfirmed worker tombstone."""

    _LAUNCHED = datetime(2026, 10, 7, 9, 0, tzinfo=UTC)
    _PAGED = datetime(2026, 10, 7, 9, 6, tzinfo=UTC)

    def test_field_defaults_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.fix_dispatch_launched_worker is None

    @pytest.mark.parametrize("paged_at", [None, _PAGED])
    def test_field_round_trips_through_json(self, paged_at: datetime | None) -> None:
        worker = LaunchedFixWorker(
            surface_ref="abc12345",
            launched_at=self._LAUNCHED,
            attention_paged_at=paged_at,
        )
        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            fix_dispatch_session_id="fix-sess",
            fix_dispatch_launched_worker=worker,
        )

        restored = TicketTask.model_validate_json(task.model_dump_json())

        assert restored.fix_dispatch_launched_worker == worker
        restored_worker = restored.fix_dispatch_launched_worker
        assert restored_worker is not None
        assert restored_worker.surface_ref == "abc12345"
        assert restored_worker.launched_at == self._LAUNCHED
        assert restored_worker.attention_paged_at == paged_at

    def test_previous_schema_version_row_loads_with_field_defaulted(self) -> None:
        """A pre-v45 fix-loop row carries no key and loads with the field None
        -- no migration filler exists for it (the v13/v38/v40/v42/v44
        precedent)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        raw: dict[str, object] = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION - 1,
            "tasks": [
                {
                    "ticket_id": "GEN-2590",
                    "client": "acme",
                    "priority": 0,
                    "status": "running",
                    "stage": "review",
                    "fix_dispatch_session_id": "fix-sess",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        task = store.tasks[0]
        assert task.fix_dispatch_session_id == "fix-sess"
        assert task.fix_dispatch_launched_worker is None


class TestLaunchMarker:
    """v58 (#2615): the claiming dispatcher's pid and process start time."""

    _PID = 4242
    _START_NS = 1_700_000_000_123_456_789

    def test_both_fields_are_required(self) -> None:
        from cw.models import LaunchMarker

        with pytest.raises(ValidationError):
            LaunchMarker.model_validate({"pid": self._PID})
        with pytest.raises(ValidationError):
            LaunchMarker.model_validate({"start_time_ns": self._START_NS})

    def test_equality_is_by_value(self) -> None:
        from cw.models import LaunchMarker

        first = LaunchMarker(pid=self._PID, start_time_ns=self._START_NS)
        same = LaunchMarker(pid=self._PID, start_time_ns=self._START_NS)
        other = LaunchMarker(pid=self._PID, start_time_ns=self._START_NS + 1)
        assert first == same
        assert first != other

    def test_marker_round_trips_through_json_on_a_row(self) -> None:
        from cw.models import LaunchMarker

        marker = LaunchMarker(pid=self._PID, start_time_ns=self._START_NS)
        task = TicketTask(ticket_id="GEN-1", client="acme", launch_marker=marker)

        restored = TicketTask.model_validate_json(task.model_dump_json())

        assert restored.launch_marker == marker

    def test_field_defaults_none(self) -> None:
        assert TicketTask(ticket_id="GEN-1", client="acme").launch_marker is None

    def test_name_resolves_to_one_object_on_every_import_path(self) -> None:
        from cw import models
        from cw.models import tasks
        from cw.models.tasks import records

        assert models.LaunchMarker is tasks.LaunchMarker is records.LaunchMarker

    def test_pre_3319_blob_loads_with_since_boot_pair_none(self) -> None:
        """#3319: additive optional fields, no DEV_QUEUE_SCHEMA_VERSION bump."""
        from cw.models import LaunchMarker

        marker = LaunchMarker.model_validate(
            {"pid": self._PID, "start_time_ns": self._START_NS}
        )

        assert marker.start_since_boot_ns is None
        assert marker.boot_id is None
        assert DEV_QUEUE_SCHEMA_VERSION == 67

    def test_new_shape_round_trips_through_json_on_a_row(self) -> None:
        from cw.models import LaunchMarker

        marker = LaunchMarker(
            pid=self._PID,
            start_time_ns=self._START_NS,
            start_since_boot_ns=98_760_000_000,
            boot_id="6f1c2a9e-0000-4000-8000-00000000000a",
        )
        task = TicketTask(ticket_id="GEN-1", client="acme", launch_marker=marker)

        restored = TicketTask.model_validate_json(task.model_dump_json())

        assert restored.launch_marker == marker

    def test_unknown_extra_keys_are_ignored(self) -> None:
        from cw.models import LaunchMarker

        marker = LaunchMarker.model_validate(
            {"pid": self._PID, "start_time_ns": self._START_NS, "future_key": 1}
        )

        assert marker == LaunchMarker(pid=self._PID, start_time_ns=self._START_NS)


class TestScopeDriftApprovalFields:
    """v40 (#2337): the operator's plan_scope_drift approval on the row."""

    def test_fields_default_none(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.scope_drift_approved_extra_files is None
        assert task.scope_drift_approved_head is None

    def test_fields_round_trip_through_json(self) -> None:
        task = TicketTask(
            ticket_id="GEN-1",
            client="acme",
            scope_drift_approved_extra_files=["a.py", "b.py"],
            scope_drift_approved_head="0123abcd" * 5,
        )
        restored = TicketTask.model_validate_json(task.model_dump_json())
        assert restored.scope_drift_approved_extra_files == ["a.py", "b.py"]
        assert restored.scope_drift_approved_head == "0123abcd" * 5

    def test_previous_schema_version_row_loads_with_fields_defaulted(self) -> None:
        """A row persisted one schema version back carries neither key, and
        loads under the current version with both default-filled to None. No
        migration filler exists for them (same precedent as v13/v38)."""
        from cw.dev_queue.migrate import migrate_dev_queue

        previous_version = DEV_QUEUE_SCHEMA_VERSION - 1
        raw: dict[str, object] = {
            "schema_version": previous_version,
            "tasks": [
                {
                    "ticket_id": "GEN-2337",
                    "client": "acme",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "stage": "impl",
                    "blocked_reason": "plan_scope_drift",
                }
            ],
        }
        store = DevQueueStore.model_validate(migrate_dev_queue(raw))
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION
        task = store.tasks[0]
        assert task.blocked_reason == "plan_scope_drift"
        assert task.scope_drift_approved_extra_files is None
        assert task.scope_drift_approved_head is None


def _legacy_outcome(
    session_id: str = "s1",
    disposition: str = "failed",
    *,
    client: str = "client-a",
    ticket_id: str = "T-1",
) -> dict[str, object]:
    return {
        "session_id": session_id,
        "ticket_id": ticket_id,
        "client": client,
        "disposition": disposition,
        "prior_status": "active",
    }


def _legacy_entry(
    session_id: str = "s1",
    *,
    client: str = "client-a",
    ticket_id: str = "T-1",
) -> dict[str, object]:
    return {
        "session_id": session_id,
        "client": client,
        "ticket_id": ticket_id,
        "reason": "live_writer",
    }


def _legacy_pending(session_id: str = "s1") -> dict[str, object]:
    return {
        "session_id": session_id,
        "ticket_id": "T-1",
        "client": "client-a",
        "prior_status": "active",
    }


class TestCodexLegacyRecoveryMarkerConsistency:
    """``validate_consistency`` rejects every marker the B2 gate cannot trust."""

    def test_consistent_failed_marker_passes(self) -> None:
        from cw.models import CodexLegacyRecoveryMarker

        marker = CodexLegacyRecoveryMarker.model_validate(
            {
                "scanned": 1,
                "failed": 1,
                "outcomes": [_legacy_outcome()],
                "unresolved": [_legacy_entry()],
                "covered_clients": ["client-a"],
            }
        )
        marker.validate_consistency()

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"schema_version": 2}, "unsupported schema_version 2"),
            ({"requeued": -1}, "counts must be non-negative"),
            (
                {
                    "scanned": 2,
                    "failed": 2,
                    "outcomes": [_legacy_outcome(), _legacy_outcome()],
                },
                "one entry per session",
            ),
            (
                {"pending": [_legacy_pending(), _legacy_pending()]},
                "pending entries must be unique",
            ),
            (
                {
                    "scanned": 1,
                    "requeued": 1,
                    "outcomes": [_legacy_outcome(disposition="requeued")],
                    "pending": [_legacy_pending()],
                },
                "pending entries must be unique and unresolved",
            ),
            ({"scanned": 1}, "counts do not match outcomes"),
            (
                {
                    "scanned": 1,
                    "failed": 1,
                    "outcomes": [_legacy_outcome()],
                    "unresolved": [_legacy_entry(), _legacy_entry()],
                },
                "unresolved entries must be unique",
            ),
            (
                {"scanned": 1, "failed": 1, "outcomes": [_legacy_outcome()]},
                "unresolved entries do not match outcomes",
            ),
            (
                {
                    "scanned": 1,
                    "failed": 1,
                    "outcomes": [_legacy_outcome()],
                    "unresolved": [_legacy_entry(ticket_id="T-other")],
                },
                "does not match its outcome",
            ),
            (
                {"covered_clients": ["client-a", "client-a"]},
                "covered clients must be unique",
            ),
            (
                {
                    "completed_at": "2026-02-01T12:00:00+00:00",
                    "scanned": 1,
                    "failed": 1,
                    "outcomes": [_legacy_outcome()],
                    "unresolved": [_legacy_entry()],
                },
                "completed marker cannot have unresolved or pending",
            ),
            (
                {
                    "completed_at": "2026-02-01T12:00:00+00:00",
                    "pending": [_legacy_pending()],
                },
                "completed marker cannot have unresolved or pending",
            ),
        ],
        ids=[
            "schema-version",
            "negative-count",
            "duplicate-outcomes",
            "duplicate-pending",
            "pending-also-resolved",
            "counts-mismatch",
            "duplicate-unresolved",
            "unresolved-missing",
            "unresolved-identity-mismatch",
            "duplicate-covered-clients",
            "completed-with-unresolved",
            "completed-with-pending",
        ],
    )
    def test_inconsistent_marker_is_rejected(
        self, fields: dict[str, object], message: str
    ) -> None:
        from cw.models import CodexLegacyRecoveryMarker

        marker = CodexLegacyRecoveryMarker.model_validate(fields)

        with pytest.raises(ValueError, match=message):
            marker.validate_consistency()


class TestLaneConcurrencyOverridePauseState:
    """The #2696 breaker/pause fields on ``LaneConcurrencyOverride``."""

    def test_new_field_defaults(self) -> None:
        from cw.models import LaneConcurrencyOverride

        override = LaneConcurrencyOverride()

        assert override.consecutive_worktree_errors == 0
        assert override.paused_at is None
        assert override.pause_source is None
        assert override.pause_trigger is None
        assert override.recent_spawn_errors == []
        assert override.circuit_trip_streak == 0
        assert override.circuit_auto_resume_at is None
        assert override.circuit_half_open is False

    def test_legacy_file_without_the_fields_loads(self) -> None:
        from cw.models import ConcurrencyOverrides

        legacy = (
            '{"lanes": {"acme/default": {"paused": true,'
            ' "consecutive_spawn_errors": 4,'
            ' "lane_starved_notify_next_eligible_at": null}}}'
        )

        override = ConcurrencyOverrides.model_validate_json(legacy).lanes[
            "acme/default"
        ]

        assert override.paused is True
        assert override.consecutive_spawn_errors == 4
        assert override.pause_source is None
        assert override.circuit_half_open is False


class TestReviewDebtAutoEnqueueConfig:
    """review.debt_autoenqueue (#3045): presence is the toggle; lane validated."""

    def test_default_is_absent(self) -> None:
        cfg = ClientConfig.model_validate({"name": "acme", "workspace_path": "/tmp/ws"})
        assert cfg.review.debt_autoenqueue is None

    def test_lane_required_and_non_empty(self) -> None:
        from cw.models.client import ReviewDebtAutoEnqueueConfig

        with pytest.raises(ValidationError):
            ReviewDebtAutoEnqueueConfig.model_validate({})
        with pytest.raises(ValidationError):
            ReviewDebtAutoEnqueueConfig(lane="")

    def test_unknown_keys_rejected_and_no_enabled_flag(self) -> None:
        from cw.models.client import ReviewDebtAutoEnqueueConfig

        with pytest.raises(ValidationError):
            ReviewDebtAutoEnqueueConfig.model_validate(
                {"lane": "debt", "enabled": True}
            )

    def test_declared_lane_passes(self) -> None:
        cfg = ClientConfig.model_validate(
            {
                "name": "acme",
                "workspace_path": "/tmp/ws",
                "lanes": [LaneConfig(name="default"), LaneConfig(name="debt")],
                "review": {"debt_autoenqueue": {"lane": "debt"}},
            }
        )
        assert cfg.review.debt_autoenqueue is not None
        assert cfg.review.debt_autoenqueue.lane == "debt"

    def test_undeclared_lane_fails_naming_the_key_and_declared_lanes(self) -> None:
        with pytest.raises(
            ValidationError, match=r"review\.debt_autoenqueue\.lane"
        ) as exc:
            ClientConfig.model_validate(
                {
                    "name": "acme",
                    "workspace_path": "/tmp/ws",
                    "lanes": [LaneConfig(name="default")],
                    "review": {"debt_autoenqueue": {"lane": "debt"}},
                }
            )
        assert "acme" in str(exc.value)
        assert "default" in str(exc.value)

    def test_no_lanes_block_fails_even_for_default_lane(self) -> None:
        # Explicit lanes only: the synthesized default must not satisfy the check.
        with pytest.raises(ValidationError, match="none"):
            ClientConfig.model_validate(
                {
                    "name": "acme",
                    "workspace_path": "/tmp/ws",
                    "review": {"debt_autoenqueue": {"lane": "default"}},
                }
            )

    def test_dump_then_revalidate_round_trips(self) -> None:
        cfg = ClientConfig.model_validate(
            {
                "name": "acme",
                "workspace_path": "/tmp/ws",
                "lanes": [LaneConfig(name="debt")],
                "review": {"debt_autoenqueue": {"lane": "debt"}},
            }
        )
        again = ClientConfig.model_validate(cfg.model_dump(mode="json"))
        assert again.review.debt_autoenqueue == cfg.review.debt_autoenqueue

    def test_toggle_is_not_stamped_into_the_context(self) -> None:
        cfg = ClientConfig.model_validate(
            {
                "name": "acme",
                "workspace_path": "/tmp/ws",
                "lanes": [LaneConfig(name="debt")],
                "review": {"debt_autoenqueue": {"lane": "debt"}},
            }
        )
        assert "debt_autoenqueue" not in str(cfg.review.to_context())

    def test_load_clients_surfaces_undeclared_lane_as_config_error(self) -> None:
        from cw.config import load_clients
        from cw.exceptions import ConfigValidationError
        from tests._clients_yaml import ClientSpec, write_clients_yaml

        write_clients_yaml(
            ClientSpec(
                name="acme",
                workspace_path=".",
                lanes=[{"name": "default"}],
                extra={"review": {"debt_autoenqueue": {"lane": "debt"}}},
            )
        )
        with pytest.raises(ConfigValidationError, match="debt_autoenqueue"):
            load_clients()


class TestWorkerTmpFallbackRetentionConfig:
    """#2682: fallback ~/.cw/tmp retention knobs on OrchestratorConfig."""

    def test_defaults(self) -> None:
        from cw.models import OrchestratorConfig

        cfg = OrchestratorConfig()
        assert cfg.worker_tmp_fallback_retention_enabled is True
        assert cfg.worker_tmp_fallback_retention_days == 7
        assert cfg.worker_tmp_fallback_retention_interval_minutes == 60

    @pytest.mark.parametrize(
        "field",
        [
            "worker_tmp_fallback_retention_days",
            "worker_tmp_fallback_retention_interval_minutes",
        ],
    )
    def test_rejects_zero(self, field: str) -> None:
        from cw.models import OrchestratorConfig

        with pytest.raises(ValidationError):
            OrchestratorConfig.model_validate({field: 0})

    def test_accepts_one_and_round_trips(self) -> None:
        from cw.models import OrchestratorConfig

        cfg = OrchestratorConfig(
            worker_tmp_fallback_retention_days=1,
            worker_tmp_fallback_retention_interval_minutes=1,
            worker_tmp_fallback_retention_enabled=False,
        )
        again = OrchestratorConfig.model_validate_json(cfg.model_dump_json())
        assert again.worker_tmp_fallback_retention_days == 1
        assert again.worker_tmp_fallback_retention_interval_minutes == 1
        assert again.worker_tmp_fallback_retention_enabled is False


class TestToleratedWorktreePaths:
    """#3693: ``review.tolerated_worktree_paths`` exact-path validation."""

    @staticmethod
    def _client(paths: list[str]) -> ClientConfig:
        return ClientConfig.model_validate(
            {
                "name": "test",
                "workspace_path": Path("/dev/null"),
                "review": {"tolerated_worktree_paths": paths},
            }
        )

    def test_default_is_empty(self) -> None:
        c = ClientConfig(name="test", workspace_path=Path("/dev/null"))
        assert c.review.tolerated_worktree_paths == []

    def test_valid_list_round_trips(self) -> None:
        c = self._client([".codex/config.toml", "docs/a-b_c.md"])
        again = ClientConfig.model_validate(c.model_dump(mode="json"))
        assert again.review.tolerated_worktree_paths == [
            ".codex/config.toml",
            "docs/a-b_c.md",
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "a*.toml",
            "a?.toml",
            "a[1].toml",
            "a]b",
            "/abs/path",
            "a/../b",
            "a\\b",
            "a\x00b",
            "",
            "dir/",
            "has space.toml",
            "café.toml",
            'quo"te',
            "x" * 201,
        ],
    )
    def test_rejects_non_exact_paths(self, path: str) -> None:
        with pytest.raises(ValidationError):
            self._client([path])

    def test_rejects_too_many_entries(self) -> None:
        with pytest.raises(ValidationError):
            self._client([f"f{i}.txt" for i in range(17)])

    def test_accepts_sixteen_entries(self) -> None:
        assert (
            len(
                self._client(
                    [f"f{i}.txt" for i in range(16)]
                ).review.tolerated_worktree_paths
            )
            == 16
        )

    def test_unknown_review_key_still_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ClientConfig.model_validate(
                {
                    "name": "test",
                    "workspace_path": Path("/dev/null"),
                    "review": {"tolerated_worktree_paths": [], "bogus": 1},
                }
            )

    def test_not_stamped_into_context(self) -> None:
        c = self._client([".codex/config.toml"])
        assert "tolerated_worktree_paths" not in c.review.to_context()
