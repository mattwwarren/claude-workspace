"""Config layer for ``pipeline.executors.finalize.review_monitor_opt_in`` (#3940).

The opt-in keeps the review-monitor exclude marker off a non-claude-native
FINALIZE PR. These tests pin the default, where it is accepted (a codex
finalize executor, at client and lane level), where it is refused (a
claude-native executor, any other stage, a non-bool) and the resolver's
lane-replaces-client semantics.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cw.executor import resolve_executor_config
from cw.models import (
    CLAUDE_NATIVE_BACKEND,
    CODEX_BACKEND,
    ClientConfig,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
    TicketTask,
)
from cw.models.orchestrator_config.lane import LaneConfig


def _codex_finalize(*, opt_in: bool) -> StageExecutorConfig:
    return StageExecutorConfig(backend=CODEX_BACKEND, review_monitor_opt_in=opt_in)


def test_default_is_false() -> None:
    assert StageExecutorConfig().review_monitor_opt_in is False
    assert StageExecutorConfig(backend=CODEX_BACKEND).review_monitor_opt_in is False


def test_accepted_on_a_codex_finalize_executor() -> None:
    pipeline = StagePipelineConfig(
        executors={Stage.FINALIZE: _codex_finalize(opt_in=True)}
    )
    assert pipeline.executors[Stage.FINALIZE].review_monitor_opt_in is True


def test_false_is_accepted_everywhere() -> None:
    pipeline = StagePipelineConfig(
        executors={
            Stage.PLAN: StageExecutorConfig(review_monitor_opt_in=False),
            Stage.FINALIZE: StageExecutorConfig(review_monitor_opt_in=False),
        }
    )
    assert pipeline.executors[Stage.PLAN].review_monitor_opt_in is False


def test_rejected_on_the_claude_native_backend() -> None:
    with pytest.raises(ValidationError, match="review_monitor_opt_in") as raised:
        StageExecutorConfig(backend=CLAUDE_NATIVE_BACKEND, review_monitor_opt_in=True)
    assert f"backend={CLAUDE_NATIVE_BACKEND!r}" in str(raised.value)


def test_rejected_when_the_backend_is_left_at_its_default() -> None:
    # `backend` defaults to claude-native, so the YAML must name codex.
    with pytest.raises(ValidationError, match="review_monitor_opt_in"):
        StageExecutorConfig.model_validate({"review_monitor_opt_in": True})


@pytest.mark.parametrize("stage", [Stage.PLAN, Stage.IMPL, Stage.REVIEW])
def test_rejected_off_the_finalize_stage(stage: Stage) -> None:
    with pytest.raises(
        ValidationError, match="only honored on the finalize stage"
    ) as e:
        StagePipelineConfig(executors={stage: _codex_finalize(opt_in=True)})
    assert f"stage={stage.value!r}" in str(e.value)


@pytest.mark.parametrize("bad", ["true", 1, "yes", None, 0])
def test_non_bools_are_rejected(bad: object) -> None:
    with pytest.raises(ValidationError):
        StageExecutorConfig.model_validate(
            {"backend": CODEX_BACKEND, "review_monitor_opt_in": bad}
        )


def test_unknown_neighbour_key_is_still_forbidden() -> None:
    with pytest.raises(ValidationError):
        StageExecutorConfig.model_validate({"review_monitor_optin": True})


def test_client_config_loads_the_client_level_opt_in(tmp_path: Path) -> None:
    client = ClientConfig.model_validate(
        {
            "name": "opt-client",
            "workspace_path": str(tmp_path),
            "default_branch": "main",
            "pipeline": {
                "executors": {
                    "finalize": {
                        "backend": CODEX_BACKEND,
                        "review_monitor_opt_in": True,
                    }
                }
            },
        }
    )
    assert client.pipeline.executors[Stage.FINALIZE].review_monitor_opt_in is True


def test_client_config_loads_the_lane_level_opt_in(tmp_path: Path) -> None:
    client = ClientConfig.model_validate(
        {
            "name": "opt-client",
            "workspace_path": str(tmp_path),
            "default_branch": "main",
            "lanes": [
                {
                    "name": "codex",
                    "pipeline": {
                        "executors": {
                            "finalize": {
                                "backend": CODEX_BACKEND,
                                "review_monitor_opt_in": True,
                            }
                        }
                    },
                }
            ],
        }
    )
    (lane,) = client.lanes
    assert lane.pipeline is not None
    assert lane.pipeline.executors[Stage.FINALIZE].review_monitor_opt_in is True


def test_client_config_refuses_a_claude_native_opt_in(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="review_monitor_opt_in"):
        ClientConfig.model_validate(
            {
                "name": "opt-client",
                "workspace_path": str(tmp_path),
                "default_branch": "main",
                "pipeline": {
                    "executors": {"finalize": {"review_monitor_opt_in": True}}
                },
            }
        )


def _client(tmp_path: Path, lane_executor: StageExecutorConfig | None) -> ClientConfig:
    lane = LaneConfig(
        name="codex",
        pipeline=(
            None
            if lane_executor is None
            else StagePipelineConfig(executors={Stage.FINALIZE: lane_executor})
        ),
    )
    return ClientConfig(
        name="opt-client",
        workspace_path=tmp_path,
        default_branch="main",
        pipeline=StagePipelineConfig(
            executors={Stage.FINALIZE: _codex_finalize(opt_in=True)}
        ),
        lanes=[lane],
    )


def _task() -> TicketTask:
    return TicketTask(
        ticket_id="T", client="opt-client", lane="codex", stage=Stage.FINALIZE
    )


def test_a_lane_finalize_block_replaces_the_clients_opt_in(tmp_path: Path) -> None:
    client = _client(tmp_path, StageExecutorConfig(backend=CODEX_BACKEND))
    resolved = resolve_executor_config(Stage.FINALIZE, _task(), client)
    assert resolved.review_monitor_opt_in is False


def test_a_lane_without_a_finalize_block_inherits_the_clients_opt_in(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path, None)
    resolved = resolve_executor_config(Stage.FINALIZE, _task(), client)
    assert resolved.review_monitor_opt_in is True
