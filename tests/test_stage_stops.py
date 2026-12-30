"""Operator stops before implementation and review: resolver, seam, guard (#4420).

ADR-0027: a configured stop must hold at the one place the stage pointer moves.
The AST guard at the bottom keeps the set of stage writers closed, so a new
route that moves a ticket forward has to be classified by a person.
"""

from __future__ import annotations

import ast
from typing import Any

import pytest

from cw.config import load_clients
from cw.dev_queue.lifecycle import _advance_stage, _advance_task_pointer
from cw.exceptions import ConfigValidationError, CwError
from cw.models import LaneConfig, QueueItemStatus, Stage
from cw.stage_stops import (
    STOP_KEYS,
    StageStopHeldError,
    is_stage_stopped,
    require_stage_entry,
    resolve_stage_gate,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.default_paths import default_path
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.stage_stop_builders import no_stop_client, stop_client
from tests._shared.workflow_text import _SRC_ROOT, _iter_src_files

STAGES = [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
KEYS = sorted(STOP_KEYS.items(), key=lambda item: item[1])


@pytest.mark.parametrize(("stage", "key"), KEYS, ids=[key for _, key in KEYS])
class TestInheritance:
    @pytest.mark.parametrize(
        ("client_set", "lane_set", "expected"),
        [
            (False, False, (None, "default")),
            (True, False, ("manual", "client")),
            (False, True, ("manual", "lane")),
            (True, True, ("manual", "lane")),
        ],
        ids=["unset", "client", "lane", "both"],
    )
    def test_lane_wins_then_client_then_no_stop(
        self,
        stage: Stage,
        key: str,
        client_set: bool,
        lane_set: bool,
        expected: tuple[str | None, str],
    ) -> None:
        lane = LaneConfig.model_validate(
            {"name": "fast", **({key: "manual"} if lane_set else {})}
        )
        fields: dict[str, Any] = {key: "manual"} if client_set else {}
        client = stop_client(lanes=[lane], **fields)

        assert resolve_stage_gate(client, "fast", stage) == expected
        assert is_stage_stopped(client, "fast", stage) is (expected[0] is not None)

    def test_an_unknown_lane_falls_to_the_client(self, stage: Stage, key: str) -> None:
        lane = LaneConfig(name="fast")
        fields: dict[str, Any] = {key: "manual"}
        client = stop_client(lanes=[lane], **fields)
        assert resolve_stage_gate(client, "ghost", stage) == ("manual", "client")

    def test_a_lane_stop_does_not_reach_a_sibling(self, stage: Stage, key: str) -> None:
        stopped = LaneConfig.model_validate({"name": "slow", key: "manual"})
        client = stop_client(lanes=[stopped, LaneConfig(name="fast")])
        assert not is_stage_stopped(client, "fast", stage)

    @pytest.mark.parametrize("on_lane", [False, True], ids=["client", "lane"])
    @pytest.mark.parametrize(
        "value", ["auto", "off", True, "operator", ["manual"], "manaul"]
    )
    def test_only_manual_is_accepted(
        self, stage: Stage, key: str, value: object, on_lane: bool
    ) -> None:
        _write(key, value, on_lane=on_lane)
        with pytest.raises(ConfigValidationError, match=key):
            load_clients()

    @pytest.mark.parametrize("on_lane", [False, True], ids=["client", "lane"])
    def test_a_misspelled_key_is_rejected(
        self, stage: Stage, key: str, on_lane: bool
    ) -> None:
        _write(f"{key}s", "manual", on_lane=on_lane)
        with pytest.raises(ConfigValidationError, match=f"{key}s"):
            load_clients()

    @pytest.mark.parametrize("on_lane", [False, True], ids=["client", "lane"])
    def test_null_equals_omitted(self, stage: Stage, key: str, on_lane: bool) -> None:
        _write(key, None, on_lane=on_lane)
        client = load_clients()["acme"]
        assert resolve_stage_gate(client, "fast", stage) == (None, "default")


def _write(key: str, value: object, *, on_lane: bool) -> None:
    lane: dict[str, object] = {"name": "fast"}
    extra: dict[str, object] = {}
    (lane if on_lane else extra)[key] = value
    write_clients_yaml(
        ClientSpec("acme", default_path("ws"), lanes=[lane], extra=extra)
    )


def test_stages_without_a_key_are_never_stopped() -> None:
    client = stop_client(impl=True, review=True)
    for stage in (Stage.HARDEN, Stage.PLAN, Stage.FINALIZE):
        assert resolve_stage_gate(client, "default", stage) == (None, "default")


class TestRequireStageEntry:
    def test_refusal_names_the_ticket_key_and_release_command(self) -> None:
        task = _make_ticket_task(ticket_id="T-9", client="test-client")
        with pytest.raises(StageStopHeldError) as caught:
            require_stage_entry(
                task, stop_client(impl=True), Stage.IMPL, operator_release=False
            )
        assert str(caught.value) == (
            "Ticket 'T-9' cannot enter stage 'impl': impl_gate: manual stops it."
            " Release it with `cw dev-queue approve T-9 -c test-client`."
        )
        assert isinstance(caught.value, CwError)
        assert caught.value.target is Stage.IMPL
        assert caught.value.key == "impl_gate"
        assert caught.value.source == "client"

    def test_an_operator_release_passes(self) -> None:
        require_stage_entry(
            _make_ticket_task(),
            stop_client(impl=True),
            Stage.IMPL,
            operator_release=True,
        )


class TestSeam:
    """Both advance functions refuse before they change anything."""

    def test_pointer_refuses_without_mutating(self) -> None:
        task = _make_ticket_task(
            stage=Stage.PLAN, status=QueueItemStatus.RUNNING, session_id="s-1"
        )
        before = task.model_dump()
        with pytest.raises(StageStopHeldError):
            _advance_task_pointer(task, STAGES, client=stop_client(impl=True))
        assert task.model_dump() == before

    def test_pointer_passes_on_an_operator_release(self) -> None:
        task = _make_ticket_task(stage=Stage.PLAN, status=QueueItemStatus.RUNNING)
        _advance_task_pointer(
            task, STAGES, client=stop_client(impl=True), operator_release=True
        )
        assert task.stage is Stage.IMPL

    def test_pointer_passes_with_no_stop(self) -> None:
        task = _make_ticket_task(stage=Stage.PLAN, status=QueueItemStatus.RUNNING)
        _advance_task_pointer(task, STAGES, client=no_stop_client())
        assert task.stage is Stage.IMPL

    @pytest.mark.parametrize(
        ("impl", "review", "key"),
        [(True, False, "impl_gate"), (False, True, "review_gate")],
        ids=["jumped-stop", "target-stop"],
    )
    def test_advance_refuses_any_stop_on_the_way(
        self, impl: bool, review: bool, key: str
    ) -> None:
        task = _make_ticket_task(stage=Stage.PLAN)
        before = task.model_dump()
        with pytest.raises(StageStopHeldError) as caught:
            _advance_stage(
                task,
                STAGES,
                Stage.REVIEW,
                client=stop_client(impl=impl, review=review),
            )
        assert caught.value.key == key
        assert task.model_dump() == before

    def test_advance_passes_on_an_operator_release(self) -> None:
        task = _make_ticket_task(stage=Stage.PLAN)
        client = stop_client(impl=True, review=True)
        _advance_stage(task, STAGES, Stage.REVIEW, client=client, operator_release=True)
        assert task.stage is Stage.REVIEW

    def test_a_row_outside_its_pipeline_still_meets_the_stop(self) -> None:
        """A lane whose stages changed under the row leaves no known start."""
        task = _make_ticket_task(stage=Stage.HARDEN)
        client = stop_client(impl=True)
        with pytest.raises(StageStopHeldError):
            _advance_stage(task, STAGES, Stage.REVIEW, client=client)

    def test_a_same_stage_call_checks_nothing(self) -> None:
        task = _make_ticket_task(stage=Stage.IMPL)
        _advance_stage(task, STAGES, Stage.IMPL, client=stop_client(impl=True))
        assert task.stage is Stage.IMPL


# -- caller guard -----------------------------------------------------------

_WRITERS = frozenset({"_advance_task_pointer", "_advance_stage", "enter_stage"})
_LIFECYCLE = "cw/dev_queue/lifecycle.py"
_APPROVAL = "cw/dev_queue/approval.py"
_SPAWN = "cw/dispatch/claim/spawn.py"

# (module, function, what it writes through) -> why it may move the pointer.
_STAGE_WRITERS: dict[tuple[str, str, str], str] = {
    # The dispatcher's own forward moves: refused at a stop, then parked.
    (
        "cw/dispatch/routing/__init__.py",
        "_stage_advance_unchecked",
        "_advance_task_pointer",
    ): "enforced",
    (
        "cw/dispatch/routing/stage_walk.py",
        "_walk_stage_pointer_forward",
        "_advance_task_pointer",
    ): "enforced",
    # A person releases exactly this stop.
    (_APPROVAL, "_approve_ticket_locked", "_advance_task_pointer"): "operator_release",
    (_APPROVAL, "_clear_signoff_gate", "_advance_task_pointer"): "operator_release",
    (
        "cw/dev_queue/requeue/stage_gate.py",
        "_apply_requeue_stage",
        "_advance_stage",
    ): "operator_release",
    # Returns early at an impl stop, before it reaches the seam.
    (_SPAWN, "_apply_plan_bypass_if_available", "_advance_stage"): "pre-checked",
    # Behind the seam: runs only after the check, or mirrors a stored row.
    (_LIFECYCLE, "_advance_stage", "enter_stage"): "seam",
    (_LIFECYCLE, "_advance_task_pointer", "enter_stage"): "seam",
    (_SPAWN, "_apply_plan_bypass_if_available", "enter_stage"): "seam",
    ("cw/dev_queue/stage_entry.py", "enter_stage", ".stage ="): "seam",
    (_LIFECYCLE, "_stage_regress", "enter_stage"): "backward",
    (_LIFECYCLE, "_stamp_salvage_stage", "enter_stage"): "terminal salvage",
    # An unsaved row: `_check_lane_and_stage` refuses it before the insert.
    ("cw/dev_queue/crud.py", "build_queued_task", "enter_stage"): "checked at insert",
    ("cw/adopt_pr.py", "build_adopted_task", "enter_stage"): "checked at insert",
}


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _stage_writes(function: ast.AST) -> set[str]:
    writes: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            name = _called_name(node)
            if name in _WRITERS:
                writes.add(name)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Attribute) and t.attr == "stage" for t in targets):
                writes.add(".stage =")
    return writes


def test_every_stage_writer_is_classified() -> None:
    """A new way to move a ticket's stage must decide how it treats a stop."""
    found = {
        (path.relative_to(_SRC_ROOT).as_posix(), node.name, write)
        for path in _iter_src_files()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for write in _stage_writes(node)
    }
    assert found == set(_STAGE_WRITERS)


def test_only_a_person_releases_a_stop() -> None:
    """``operator_release=`` appears at the classified release sites alone."""
    found = {
        (path.relative_to(_SRC_ROOT).as_posix(), node.name)
        for path in _iter_src_files()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef)
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and _called_name(call) in _WRITERS
        and any(kw.arg == "operator_release" for kw in call.keywords)
    }
    releases = {
        (module, name)
        for (module, name, _), kind in _STAGE_WRITERS.items()
        if kind == "operator_release"
    }
    assert found == releases


# The direct-entry functions (#4423) that take ``operator_release`` from a caller.
_DIRECT_ENTRY = frozenset(
    {
        "requeue_ticket",
        "precheck_requeue",
        "add_ticket",
        "_check_lane_and_stage",
        "refuse_unreleased_add",
        "_apply_requeue_stage",
        "_classify_requeue_move",
        "_refuse_unreleased_stop",
        "unreleased_stop",
    }
)
_NOT_A_WORKER = "not in_dispatch_worker()"
_FORWARDED = "operator_release"
_CLI_CRUD = "cw/cli/dev_queue/crud.py"
_CRUD = "cw/dev_queue/crud.py"
_ENTRY = "cw/dev_queue/direct_entry.py"
_GATE = "cw/dev_queue/requeue/stage_gate.py"
_CORE = "cw/dev_queue/requeue/core.py"

# (module, enclosing function, callee, the value it passes). Only a CLI command
# decides that a person asked; everything below it forwards that answer.
_RELEASE_SOURCES = {
    (_CLI_CRUD, "dev_queue_add", "add_ticket", _NOT_A_WORKER),
    ("cw/cli/dev_queue/_adopt.py", "run_adopt", "add_ticket", _NOT_A_WORKER),
    (_CLI_CRUD, "dev_queue_requeue", "requeue_ticket", _FORWARDED),
    (_CLI_CRUD, "dev_queue_requeue", "precheck_requeue", _FORWARDED),
    (_CLI_CRUD, "_precheck", "precheck_requeue", _FORWARDED),
    (_CRUD, "add_ticket", "_check_lane_and_stage", _FORWARDED),
    (_CRUD, "_check_lane_and_stage", "refuse_unreleased_add", _FORWARDED),
    (_ENTRY, "refuse_unreleased_add", "unreleased_stop", _FORWARDED),
    (_CORE, "precheck_requeue", "_classify_requeue_move", _FORWARDED),
    (_CORE, "requeue_ticket", "_apply_requeue_stage", _FORWARDED),
    (_GATE, "_apply_requeue_stage", "_classify_requeue_move", _FORWARDED),
    (_GATE, "_apply_requeue_stage", "_advance_stage", _FORWARDED),
    (_GATE, "_classify_requeue_move", "_refuse_unreleased_stop", _FORWARDED),
    (_GATE, "_refuse_unreleased_stop", "unreleased_stop", _FORWARDED),
}


def _release_sources(tree: ast.AST, module: str) -> set[tuple[str, str, str, str]]:
    """Each call that passes ``operator_release`` into direct entry, or out of it."""
    return {
        (module, node.name, name, ast.unparse(kw.value))
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and (name := _called_name(call)) is not None
        and (name in _DIRECT_ENTRY or node.name in _DIRECT_ENTRY)
        for kw in call.keywords
        if kw.arg == "operator_release"
    }


def test_only_a_cli_command_says_a_person_asked() -> None:
    """No automatic caller may pass ``operator_release`` to a direct entry."""
    trees = {
        path.relative_to(_SRC_ROOT).as_posix(): ast.parse(
            path.read_text(encoding="utf-8")
        )
        for path in _iter_src_files()
    }
    found: set[tuple[str, str, str, str]] = set()
    for module, tree in trees.items():
        found |= _release_sources(tree, module)
    assert found == _RELEASE_SOURCES

    # `requeue` computes the answer once, for its pre-check and the real call.
    assigned = [
        ast.unparse(node.value)
        for node in ast.walk(trees[_CLI_CRUD])
        if isinstance(node, ast.Assign)
        and [ast.unparse(target) for target in node.targets] == [_FORWARDED]
    ]
    assert assigned == [_NOT_A_WORKER]


def test_the_release_guard_sees_an_automatic_caller() -> None:
    tree = ast.parse(
        "def heal(task):\n    lib.requeue_ticket(task, 'c', operator_release=True)\n"
    )
    assert _release_sources(tree, "cw/x.py") == {
        ("cw/x.py", "heal", "requeue_ticket", "True")
    }
