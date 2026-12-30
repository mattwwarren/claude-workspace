"""CLI surfaces of the operator stage stops (#4420).

``cw config stops`` shows them, ``cw spawn`` refuses the one prompt that would
run through them, and ``cw dev-queue move`` says when a lane change drops one.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.config import orchestrator_config_file
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events
from cw.models import (
    DevQueueStore,
    LaneConfig,
    OrchestratorEventType,
    Stage,
    StagePipelineConfig,
)
from tests._clients_yaml import write_clients_yaml
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.stage_stop_builders import no_stop_client, stop_client

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result

    from cw.models import ClientConfig

_UNSET = {"value": None, "source": "default"}
_NO_FINALIZE = {"finalize_gate": _UNSET, "signoff": _UNSET}
_NOTES = [
    "A stop is approval to start the next stage. It does not limit actions inside"
    " a stage: the implementation stage pushes the branch before a review stop"
    " applies. Set impl_gate to stop before that push.",
    "Interactive /auto-dev runs outside cw's control; these stops do not apply to it.",
    "Ticket-level settings (--hold-finalize, --signoff, scope_hint: large) are not"
    " shown.",
    "cw spawn refuses the /auto-dev monolith only when a lane has impl_gate or"
    " review_gate. finalize_gate and signoff do not refuse it, and a monolith spawn"
    " is not held by them.",
]


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(main, list(args))


def _stops(*args: str) -> dict[str, Any]:
    result = _invoke("config", "stops", "--json", *args)
    assert result.exit_code == 0, result.output
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


def _write_global(text: str) -> None:
    path = orchestrator_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _manual(source: str, value: str = "manual") -> dict[str, str]:
    return {"value": value, "source": source}


class TestConfigStopsJson:
    def test_exact_shape(self) -> None:
        lanes = [
            LaneConfig(name="fast"),
            LaneConfig(name="slow", review_gate="manual", signoff="operator"),
        ]
        write_clients_yaml(
            stop_client("zeta"), stop_client("acme", impl=True, lanes=lanes)
        )
        client_level = {
            "impl": _manual("client"),
            "review": _UNSET,
            "finalize": _NO_FINALIZE,
        }
        none = {"impl": _UNSET, "review": _UNSET, "finalize": _NO_FINALIZE}

        assert _stops() == {
            "schema_version": 1,
            "clients": [
                {
                    "client": "acme",
                    "stops": client_level,
                    "lanes": [
                        {
                            "lane": "fast",
                            "declared": True,
                            "stops": client_level,
                            "warnings": [],
                        },
                        {
                            "lane": "slow",
                            "declared": True,
                            "stops": {
                                "impl": _manual("client"),
                                "review": _manual("lane"),
                                "finalize": {
                                    "finalize_gate": _UNSET,
                                    "signoff": _manual("lane", "operator"),
                                },
                            },
                            "warnings": [],
                        },
                    ],
                },
                {
                    "client": "zeta",
                    "stops": none,
                    "lanes": [
                        {
                            "lane": "default",
                            "declared": False,
                            "stops": none,
                            "warnings": [],
                        }
                    ],
                },
            ],
            "notes": _NOTES,
        }

    def test_one_client(self) -> None:
        write_clients_yaml(stop_client("zeta"), stop_client("acme"))
        assert [c["client"] for c in _stops("-c", "zeta")["clients"]] == ["zeta"]

    def test_an_unknown_client_is_refused(self) -> None:
        write_clients_yaml(stop_client("acme"))
        result = _invoke("config", "stops", "-c", "ghost")
        assert result.exit_code != 0
        assert "ghost" in result.output

    def test_no_clients(self) -> None:
        write_clients_yaml()
        assert _stops() == {"schema_version": 1, "clients": [], "notes": _NOTES}

    @pytest.mark.parametrize(
        ("lane", "global_yaml", "gate", "signoff"),
        [
            ({}, "", _UNSET, _UNSET),
            ({"finalize_gate": "manual"}, "", _manual("lane"), _UNSET),
            ({"signoff": "operator"}, "", _UNSET, _manual("lane", "operator")),
            ({}, "default_finalize_gate: manual\n", _manual("global"), _UNSET),
            (
                {},
                "default_signoff: operator\n",
                _UNSET,
                _manual("global", "operator"),
            ),
            (
                {"finalize_gate": "manual"},
                "default_finalize_gate: manual\n",
                _manual("lane"),
                _UNSET,
            ),
            (
                {},
                "default_finalize_gate: auto\ndefault_signoff: none\n",
                _UNSET,
                _UNSET,
            ),
        ],
        ids=[
            "unset",
            "lane-gate",
            "lane-signoff",
            "global-gate",
            "global-signoff",
            "lane-over-global",
            "explicit-off",
        ],
    )
    def test_finalize_inheritance(
        self,
        lane: dict[str, str],
        global_yaml: str,
        gate: dict[str, str],
        signoff: dict[str, str],
    ) -> None:
        if global_yaml:
            _write_global(global_yaml)
        lanes = [LaneConfig.model_validate({"name": "fast", **lane})]
        write_clients_yaml(stop_client("acme", lanes=lanes))

        shown = _stops()["clients"][0]["lanes"][0]["stops"]["finalize"]

        assert shown == {"finalize_gate": gate, "signoff": signoff}

    @pytest.mark.parametrize("global_yaml", ["", "default_finalize_gate: manual\n"])
    def test_a_client_finalize_gate_is_shown_as_the_clients(
        self, global_yaml: str
    ) -> None:
        if global_yaml:
            _write_global(global_yaml)
        lanes = [
            LaneConfig(name="fast"),
            LaneConfig(name="slow", finalize_gate="manual"),
        ]
        write_clients_yaml(stop_client("acme", lanes=lanes, finalize_gate="manual"))

        (client,) = _stops()["clients"]

        shown = [client, *client["lanes"]]
        assert [s["stops"]["finalize"]["finalize_gate"] for s in shown] == [
            _manual("client"),
            _manual("client"),
            _manual("lane"),
        ]

    @pytest.mark.parametrize(
        ("lane", "stages", "code", "message"),
        [
            (
                {"review_gate": "manual"},
                [Stage.PLAN, Stage.IMPL, Stage.FINALIZE],
                "stop_unenforceable_absent",
                "review_gate: manual cannot be enforced: stage 'review' is not in"
                " this lane's pipeline. Dispatch refuses this lane's tickets until"
                " the key is removed or the stage is added.",
            ),
            (
                {"impl_gate": "manual"},
                [Stage.IMPL, Stage.REVIEW, Stage.FINALIZE],
                "stop_unenforceable_first",
                "impl_gate: manual cannot be enforced: stage 'impl' is the first"
                " stage of this lane's pipeline. Dispatch refuses this lane's"
                " tickets until the key is removed or the stage is added.",
            ),
            (
                {"finalize_gate": "manual"},
                [Stage.PLAN, Stage.IMPL, Stage.FINALIZE],
                "finalize_stop_without_review",
                "finalize_gate has no effect: this lane's pipeline has no review"
                " stage, so the stop before finalize is never applied.",
            ),
            (
                {"signoff": "operator"},
                [Stage.PLAN, Stage.IMPL, Stage.FINALIZE],
                "finalize_stop_without_review",
                "signoff has no effect: this lane's pipeline has no review"
                " stage, so the stop before finalize is never applied.",
            ),
        ],
    )
    def test_warnings(
        self, lane: dict[str, str], stages: list[Stage], code: str, message: str
    ) -> None:
        pipeline = StagePipelineConfig(stages=stages)
        lanes = [
            LaneConfig.model_validate({"name": "fast", "pipeline": pipeline, **lane})
        ]
        write_clients_yaml(stop_client("acme", lanes=lanes))

        warnings = _stops()["clients"][0]["lanes"][0]["warnings"]
        assert warnings == [{"code": code, "message": message}]
        assert f"    warning: {message}" in _invoke("config", "stops").output


def test_human_output() -> None:
    _write_global("default_finalize_gate: manual\n")
    lanes = [LaneConfig(name="fast", review_gate="manual")]
    write_clients_yaml(stop_client("acme", impl=True, lanes=lanes))

    result = _invoke("config", "stops", "-c", "acme")

    assert result.exit_code == 0, result.output
    finalize = (
        "    before finalize: finalize_gate=manual (global), signoff=none (default)"
    )
    assert result.output.splitlines() == [
        "acme",
        "  client-level",
        "    before implementation: manual (client)",
        "    before review: none (default)",
        finalize,
        "  lane fast",
        "    before implementation: manual (client)",
        "    before review: manual (lane)",
        finalize,
        "Notes:",
        *(f"  - {note}" for note in _NOTES),
    ]


@pytest.fixture
def spawns(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Every spawn that got past the refusal."""
    calls: list[dict[str, object]] = []

    def _spawn(**kwargs: object) -> str:
        calls.append(kwargs)
        return "sess-new"

    monkeypatch.setattr("cw.cli.spawn._spawn_create_impl", _spawn)
    return calls


def _spawn(tmp_path: Path, client: ClientConfig, prompt: str) -> Result:
    write_clients_yaml(client)
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(prompt, encoding="utf-8")
    return _invoke(
        "spawn",
        "--client",
        client.name,
        "--worktree",
        str(tmp_path),
        "--prompt-file",
        str(prompt_file),
    )


_MONOLITH = "\n/auto-dev T-1 --headless\n"


class TestSpawnMonolith:
    @pytest.mark.parametrize(
        ("client", "configured"),
        [
            (
                stop_client("acme", impl=True),
                "lane 'default' stops before implementation (impl_gate: manual, from"
                " client)",
            ),
            (
                stop_client("acme", review=True),
                "lane 'default' stops before review (review_gate: manual, from client)",
            ),
            (
                stop_client(
                    "acme",
                    lanes=[
                        LaneConfig(name="fast"),
                        LaneConfig(name="slow", impl_gate="manual"),
                    ],
                ),
                "lane 'slow' stops before implementation (impl_gate: manual, from"
                " lane)",
            ),
            (
                stop_client(
                    "acme",
                    impl=True,
                    lanes=[LaneConfig(name="slow", review_gate="manual")],
                ),
                "lane 'slow' stops before implementation (impl_gate: manual, from"
                " client); lane 'slow' stops before review (review_gate: manual,"
                " from lane)",
            ),
        ],
        ids=["client-impl", "client-review", "lane-impl", "both"],
    )
    def test_it_is_refused_naming_the_lane_and_the_way_out(
        self,
        tmp_path: Path,
        spawns: list[dict[str, object]],
        client: ClientConfig,
        configured: str,
    ) -> None:
        result = _spawn(tmp_path, client, _MONOLITH)

        assert result.exit_code != 0
        assert spawns == []
        assert (
            "Refusing to spawn the /auto-dev monolith for client 'acme': it runs"
            " every stage in one session, so cw cannot hold it at a stop."
            f" Configured: {configured}. To run one stage, put `/auto-dev-plan"
            " <ticket> --headless` in the prompt file. Or run `cw dev-queue add"
            " <ticket> -c acme --lane <lane>` and release each stop with `cw"
            " dev-queue approve <ticket> -c acme`, or remove the stop from the"
            " configuration. Interactive /auto-dev is outside cw's control; these"
            " stops do not apply to it."
        ) in result.output

    @pytest.mark.parametrize(
        "prompt",
        ["/auto-dev-plan T-1 --headless", "Explain /auto-dev to me", ""],
        ids=["one-stage", "mention", "empty"],
    )
    def test_other_prompts_spawn(
        self, tmp_path: Path, spawns: list[dict[str, object]], prompt: str
    ) -> None:
        result = _spawn(tmp_path, stop_client("acme", impl=True), prompt)
        assert result.exit_code == 0, result.output
        assert len(spawns) == 1

    @pytest.mark.parametrize(
        ("lane", "global_yaml"),
        [
            ({}, ""),
            ({}, "default_signoff: operator\n"),
            ({}, "default_finalize_gate: manual\n"),
            ({"finalize_gate": "manual"}, ""),
            ({"signoff": "operator"}, ""),
        ],
        ids=["none", "global-signoff", "global-gate", "lane-gate", "lane-signoff"],
    )
    def test_the_older_gates_never_refuse_it(
        self,
        tmp_path: Path,
        spawns: list[dict[str, object]],
        lane: dict[str, str],
        global_yaml: str,
    ) -> None:
        if global_yaml:
            _write_global(global_yaml)
        lanes = [LaneConfig.model_validate({"name": "default", **lane})]
        result = _spawn(tmp_path, stop_client("acme", lanes=lanes), _MONOLITH)
        assert result.exit_code == 0, result.output
        assert len(spawns) == 1

    def test_a_missing_prompt_file_keeps_its_own_error(
        self, tmp_path: Path, spawns: list[dict[str, object]]
    ) -> None:
        """The refusal reads the file early; it must not replace that error."""
        write_clients_yaml(no_stop_client("acme"))
        args = ("spawn", "--client", "acme", "--worktree", str(tmp_path))
        result = _invoke(*args, "--prompt-file", str(tmp_path / "gone.txt"))
        assert result.exit_code == 0, result.output
        assert len(spawns) == 1


class TestMoveWarning:
    @pytest.mark.parametrize(
        ("source", "target", "lost"),
        [
            ({"impl_gate": "manual"}, {}, "implementation"),
            (
                {"impl_gate": "manual", "review_gate": "manual"},
                {"finalize_gate": "manual"},
                "implementation, review",
            ),
            ({"signoff": "operator"}, {"review_gate": "manual"}, "finalize"),
        ],
        ids=["one", "two-lost-one-gained", "finalize"],
    )
    def test_a_lost_stop_is_named(
        self, source: dict[str, object], target: dict[str, object], lost: str
    ) -> None:
        result = _move(source, target)
        assert result.stderr.splitlines() == [
            "Warning: lane 'fast' has fewer stops than lane 'slow': no stop before"
            f" {lost} applies to T-1 now."
        ]

    @pytest.mark.parametrize(
        ("source", "target"),
        [
            ({}, {}),
            ({"impl_gate": "manual"}, {"impl_gate": "manual"}),
            ({}, {"review_gate": "manual"}),
            ({"signoff": "operator"}, {"finalize_gate": "manual"}),
        ],
        ids=["none", "equal", "added", "finalize-by-the-other-key"],
    )
    def test_equal_or_added_stops_are_silent(
        self, source: dict[str, object], target: dict[str, object]
    ) -> None:
        assert _move(source, target).stderr == ""

    @pytest.mark.parametrize("key", ["finalize_gate", "signoff"])
    def test_a_finalize_stop_without_a_review_stage_is_lost(self, key: str) -> None:
        value = {"finalize_gate": "manual", "signoff": "operator"}[key]
        pipeline = StagePipelineConfig(stages=[Stage.PLAN, Stage.IMPL, Stage.FINALIZE])

        result = _move({key: value}, {key: value, "pipeline": pipeline})

        assert result.stderr.splitlines() == [
            "Warning: lane 'fast' has fewer stops than lane 'slow': no stop before"
            " finalize applies to T-1 now."
        ]

    @pytest.mark.parametrize(
        "global_yaml",
        ["max_parallel_clients: many\n", "default_signoff: [\n"],
        ids=["invalid-value", "invalid-yaml"],
    )
    def test_an_unloadable_config_does_not_fail_the_move(
        self, global_yaml: str
    ) -> None:
        _write_global(global_yaml)

        result = _move({}, {}, "--priority", "7")

        assert (
            "Warning: the stops of lane 'slow' and lane 'fast' could not be compared:"
        ) in result.stderr
        assert "Reprioritized T-1 (acme)" in result.stdout
        recorded = [event.type for event in read_events()]
        assert OrchestratorEventType.TICKET_MOVED in recorded
        assert OrchestratorEventType.TICKET_REPRIORITIZED in recorded


def _move(source: dict[str, object], target: dict[str, object], *extra: str) -> Result:
    lanes = [
        LaneConfig.model_validate({"name": "slow", **source}),
        LaneConfig.model_validate({"name": "fast", **target}),
    ]
    write_clients_yaml(stop_client("acme", lanes=lanes))
    row = _make_ticket_task(client="acme", lane="slow")
    save_dev_queue(DevQueueStore(tasks=[row]))
    result = _invoke("dev-queue", "move", "T-1", "-c", "acme", "--to", "fast", *extra)
    assert result.exit_code == 0, result.output
    assert load_dev_queue().tasks[0].lane == "fast"
    return result
