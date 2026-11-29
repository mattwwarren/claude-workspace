"""The review-monitor exclude marker on codex FINALIZE PRs (#3940).

A codex FINALIZE PR leads its body with ``<!-- cw-review-monitor: exclude -->``
so review-monitor's automatic discovery skips it, unless the lane opted in
(``pipeline.executors.finalize.review_monitor_opt_in``). The create path writes
the marker in the body ``gh pr create`` receives; a reuse run stamps it at the
Step 4d PR-body write. Runs go through the ``cw codex run --stage finalize``
driver against the shared FINALIZE harness.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from cw.codex_finalize import _run
from cw.models import (
    CODEX_BACKEND,
    ClientConfig,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
)
from cw.models.orchestrator_config.lane import LaneConfig
from cw.stage_verification.finalize_result import (
    REVIEW_MONITOR_EXCLUDE_MARKER,
    FinalizeTurnDocument,
)
from tests import _review_monitor_helpers as helpers
from tests._tool_fakes import finalize_document
from tests.test_codex_finalize_run import (
    BODY,
    BRANCH,
    PR_URL,
    TICKET,
    TITLE,
    Harness,
    _logged_gate,
    _pr_list,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["harness"]

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

_MARKER = REVIEW_MONITOR_EXCLUDE_MARKER
_LANE = "codex-lane"
_SEARCH = ("gh", "search", "prs")
_EXCLUDE_LINE = re.compile(rf"^{re.escape(_MARKER)}[ \t\r]*$", re.MULTILINE)


def _codex_finalize(*, opt_in: bool) -> StageExecutorConfig:
    return StageExecutorConfig(backend=CODEX_BACKEND, review_monitor_opt_in=opt_in)


def _client(
    h: Harness, *, client_opt_in: bool | None = None, lane_opt_in: bool | None = None
) -> ClientConfig:
    """A client with the given client-level and lane-level finalize opt-ins."""
    executors = (
        {}
        if client_opt_in is None
        else {Stage.FINALIZE: _codex_finalize(opt_in=client_opt_in)}
    )
    lanes = []
    if lane_opt_in is not None:
        lanes.append(
            LaneConfig(
                name=_LANE,
                pipeline=StagePipelineConfig(
                    executors={Stage.FINALIZE: _codex_finalize(opt_in=lane_opt_in)}
                ),
            )
        )
    return ClientConfig(
        name="test",
        workspace_path=h.worktree,
        default_branch="main",
        pipeline=StagePipelineConfig(executors=executors),
        lanes=lanes,
    )


def _created_body(h: Harness) -> str:
    (created,) = h.created()
    assert created.body_file is not None
    return created.body_file


def _edits(h: Harness) -> list[str]:
    return [r.body_file or "" for r in h.gh.records if r.argv[1:3] == ["pr", "edit"]]


def _reuse(h: Harness, body: str | None) -> None:
    """Script an open PR whose Step 4d body read returns *body* (``None``: fails)."""
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    if body is None:
        h.gh.reply("pr", "view", PR_URL, "--json", "body,headRefOid", returncode=1)
        return
    h.gh.reply(
        "pr",
        "view",
        PR_URL,
        "--json",
        "body,headRefOid",
        stdout=json.dumps({"body": body, "headRefOid": h.head}),
    )


def _marked(body: str) -> bool:
    return _EXCLUDE_LINE.search(body) is not None


# --- the create path ---------------------------------------------------------------


def test_the_default_create_body_carries_the_marker(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    body = _created_body(h)
    assert body == f"Closes #{TICKET}\n\n{_MARKER}\n\n{BODY}"
    assert _edits(h) == []


def test_a_ci_deferred_park_still_carries_the_marker(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = harness(gates=_logged_gate(tmp_path, "lint"))
    h.gates.defer(("lint", ("ci-lint",)))
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "blocked"
    assert _marked(_created_body(h))
    assert h.arm.calls() == []


def test_a_non_numeric_ticket_id_still_gets_the_marker() -> None:
    state = SimpleNamespace(
        override_section=None, facts=SimpleNamespace(ticket_id="ENG-7")
    )
    doc = FinalizeTurnDocument(pr_title="t", pr_body=BODY, override_section="")
    body = _run._pr_body(
        doc, cast("Any", state), Path("/nonexistent"), monitor_opt_in=False
    )
    assert body == f"{_MARKER}\n\n{BODY}"


def test_the_opt_in_omits_the_marker_from_a_non_numeric_ticket_body() -> None:
    state = SimpleNamespace(
        override_section=None, facts=SimpleNamespace(ticket_id="ENG-7")
    )
    doc = FinalizeTurnDocument(pr_title="t", pr_body=BODY, override_section="")
    body = _run._pr_body(
        doc, cast("Any", state), Path("/nonexistent"), monitor_opt_in=True
    )
    assert body == BODY


def test_a_client_level_opt_in_omits_the_marker(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=True)
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    assert _created_body(h) == f"Closes #{TICKET}\n\n{BODY}"


def test_a_lane_level_opt_in_omits_the_marker(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"lane": _LANE})
    h.client = _client(h, lane_opt_in=True)
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    assert not _marked(_created_body(h))


def test_a_lane_finalize_block_replaces_the_clients_opt_in(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"lane": _LANE})
    h.client = _client(h, client_opt_in=True, lane_opt_in=False)
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    assert _marked(_created_body(h))


# --- the reuse path --------------------------------------------------------------


def test_a_reuse_run_on_an_unmarked_body_adds_the_marker_in_one_edit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _reuse(h, BODY)
    assert h.run().status == "shipped"
    assert _edits(h) == [f"{_MARKER}\n\n{BODY}"]


def test_a_reuse_run_on_a_marked_body_makes_no_edit(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _reuse(h, f"{_MARKER}\n\n{BODY}")
    assert h.run().status == "shipped"
    assert _edits(h) == []


def test_an_opted_in_reuse_run_does_not_stamp(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=True)
    _reuse(h, BODY)
    assert h.run().status == "shipped"
    assert _edits(h) == []


def test_an_opted_in_reuse_run_never_removes_a_marker(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=True)
    _reuse(h, f"{_MARKER}\n\n{BODY}")
    assert h.run().status == "shipped"
    assert _edits(h) == []


def test_an_unreadable_body_ships_with_the_unverified_friction(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _reuse(h, None)
    result = h.run()
    assert result.status == "shipped"
    assert "review_monitor_exclusion_unverified" in result.friction_highlights
    assert _edits(h) == []


def test_an_opted_in_unreadable_body_has_no_unverified_friction(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=True)
    _reuse(h, None)
    result = h.run()
    assert result.status == "shipped"
    assert "review_monitor_exclusion_unverified" not in result.friction_highlights


def test_a_failed_stamp_edit_blocks_before_the_arm(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _reuse(h, BODY)
    h.gh.reply("pr", "edit", returncode=1, stderr="boom")
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "operator_unavailable"
    assert result.blocker.retry_eligible is True
    assert "arm-automerge" not in [c[0] for c in h.arm.calls()]


def test_a_created_run_does_not_stamp_again(
    harness: Callable[..., Harness],
) -> None:
    """The create body already carries the marker, so Step 4d adds no edit."""
    h = harness()
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    # The Step 4d read sees the body the PR was created with.
    h.gh.reply(
        "pr",
        "view",
        PR_URL,
        "--json",
        "body,headRefOid",
        stdout=json.dumps(
            {"body": f"Closes #{TICKET}\n\n{_MARKER}\n\n{BODY}", "headRefOid": h.head}
        ),
    )
    assert h.run().status == "shipped"
    assert _edits(h) == []


def test_a_created_run_with_an_unreadable_body_has_no_unverified_friction(
    harness: Callable[..., Harness],
) -> None:
    """The create body carries the marker, so a failed Step 4d read verifies nothing."""
    h = harness()
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    h.gh.reply("pr", "view", PR_URL, "--json", "body,headRefOid", returncode=1)
    result = h.run()
    assert result.status == "shipped"
    assert "review_monitor_exclusion_unverified" not in result.friction_highlights
    assert _marked(_created_body(h))


# --- end to end through review-monitor discovery -----------------------------------


def _discover(monkeypatch: pytest.MonkeyPatch, body: str) -> dict[str, Any]:
    found = [{"number": 9, "title": TITLE, "body": body}]
    route = ("gh", "pr", "view", "9", "--json", "headRefOid")
    helpers.FakeCommands().add(_SEARCH, json.dumps(found)).add(
        route, "sha-9\n"
    ).install(monkeypatch)
    result: dict[str, Any] = helpers.get("cmd_discover")(helpers.REPO, 3, "/r")
    return result


def test_the_default_created_body_is_excluded_by_discovery(
    harness: Callable[..., Harness],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness()
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    result = _discover(monkeypatch, _created_body(h))
    assert result["excluded"] == [9]
    assert result["registered"] == []


def test_an_opted_in_created_body_is_registered_by_discovery(
    harness: Callable[..., Harness],
    review_monitor_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness()
    h.client = _client(h, client_opt_in=True)
    h.turn(finalize_document(pr_title=TITLE, pr_body=BODY))
    assert h.run().status == "shipped"
    result = _discover(monkeypatch, _created_body(h))
    assert result["registered"] == [9]
    assert result["excluded"] == []
