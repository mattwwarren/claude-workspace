"""Tests for cw.codex_plan._argv: the read-only PLAN turn argv (#3060 R2, R4)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.codex_plan._argv import (
    PLAN_TRACKER_READ_TOOLS,
    PlanArgvPolicyError,
    build_plan_argv,
    read_tools_for,
    require_plan_approval_argv,
)
from cw.codex_review import _exec_policy_argv
from cw.models.orchestrator_config.constants import CODEX_BACKEND
from cw.tracker import TRACKER_LINEAR
from cw.tracker_io import TrackerIoConfigError, TrackerIoReason
from tests._shared.bindings_builders import LINEAR_RENAMED_TOOLS, bindings_linear_mcp

if TYPE_CHECKING:
    from pathlib import Path


def _argv(
    tmp_path: Path,
    *,
    model: str | None = "gpt-x",
    reasoning_effort: str | None = "high",
    mcp_server: str | None = None,
    tracker: str | None = None,
    other_servers: tuple[str, ...] = (),
) -> list[str]:
    return build_plan_argv(
        schema_path=tmp_path / "schema.json",
        output_path=tmp_path / "out.json",
        model=model,
        reasoning_effort=reasoning_effort,
        mcp_server=mcp_server,
        read_tools=None if tracker is None else read_tools_for(tracker),
        other_servers=other_servers,
    )


def _value_after(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def test_argv_carries_the_contiguous_policy_after_codex_exec(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert argv[:2] == ["codex", "exec"]
    assert argv[2:4] == _exec_policy_argv()
    assert argv.count("approval_policy=never") == 1
    assert "--sandbox" not in argv


def test_argv_carries_schema_output_and_the_audit_stream(tmp_path: Path) -> None:
    argv = _argv(tmp_path)
    assert _value_after(argv, "--output-schema") == str(tmp_path / "schema.json")
    assert _value_after(argv, "-o") == str(tmp_path / "out.json")
    assert "--json" in argv
    assert "--ephemeral" in argv
    assert "--skip-git-repo-check" not in argv


def test_model_and_reasoning_pins_come_from_the_caller(tmp_path: Path) -> None:
    argv = _argv(tmp_path, model="gpt-plan", reasoning_effort="medium")
    assert argv[-2:] == ["-m", "gpt-plan"]
    assert "model_reasoning_effort=medium" in argv


def test_no_model_and_no_effort_add_nothing(tmp_path: Path) -> None:
    argv = _argv(tmp_path, model=None, reasoning_effort=None)
    assert "-m" not in argv
    assert not any(a.startswith("model_reasoning_effort") for a in argv)


def test_non_github_enables_only_the_read_tools(tmp_path: Path) -> None:
    argv = _argv(
        tmp_path,
        mcp_server="linear",
        tracker=TRACKER_LINEAR,
        other_servers=("linear", "notion"),
    )
    allowlist = json.dumps(["get_issue", "list_comments"], separators=(",", ":"))
    assert f"mcp_servers.linear.enabled_tools={allowlist}" in argv
    assert "mcp_servers.notion.enabled=false" in argv
    assert "mcp_servers.linear.enabled=false" not in argv
    assert PLAN_TRACKER_READ_TOOLS[TRACKER_LINEAR] == ("get_issue", "list_comments")


def test_github_enables_no_tool_and_disables_every_server(tmp_path: Path) -> None:
    argv = _argv(tmp_path, other_servers=("linear", "notion"))
    assert not any("enabled_tools" in a for a in argv)
    assert "mcp_servers.linear.enabled=false" in argv
    assert "mcp_servers.notion.enabled=false" in argv


def test_require_approval_accepts_the_built_argv(tmp_path: Path) -> None:
    require_plan_approval_argv(_argv(tmp_path))


def test_require_approval_refuses_a_missing_approval_override() -> None:
    argv = ["codex", "exec", "--json", "--ephemeral"]
    with pytest.raises(PlanArgvPolicyError):
        require_plan_approval_argv(argv)


def test_require_approval_refuses_a_duplicated_approval_override(
    tmp_path: Path,
) -> None:
    argv = [*_argv(tmp_path), *_exec_policy_argv()]
    with pytest.raises(PlanArgvPolicyError):
        require_plan_approval_argv(argv)


def test_invalid_server_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TrackerIoConfigError) as excinfo:
        _argv(tmp_path, mcp_server="bad.name", tracker=TRACKER_LINEAR)
    assert excinfo.value.reason is TrackerIoReason.MCP_SERVER_UNNAMED


def test_unsupported_tracker_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TrackerIoConfigError) as excinfo:
        _argv(tmp_path, mcp_server="jira", tracker="jira")
    assert excinfo.value.reason is TrackerIoReason.TRACKER_UNSUPPORTED


class TestResolvedReadTools:
    """The PLAN read tools come from the binding; the table is the default (#3703)."""

    def test_default_read_tools_are_the_table_for_linear(self) -> None:
        assert read_tools_for(TRACKER_LINEAR) == ("get_issue", "list_comments")

    def test_renamed_bound_read_tools_reach_the_allowlist(self, tmp_path: Path) -> None:
        tickets = bindings_linear_mcp(tools=LINEAR_RENAMED_TOOLS).tickets
        tools = read_tools_for(TRACKER_LINEAR, tickets, CODEX_BACKEND)
        assert tools == ("linear_get_issue", "linear_list_comments")
        argv = build_plan_argv(
            schema_path=tmp_path / "schema.json",
            output_path=tmp_path / "out.json",
            model=None,
            reasoning_effort=None,
            mcp_server="linear",
            read_tools=tools,
            other_servers=(),
        )
        assert (
            'mcp_servers.linear.enabled_tools=["linear_get_issue",'
            '"linear_list_comments"]'
        ) in argv

    def test_unsupported_tracker_without_a_binding_raises(self) -> None:
        with pytest.raises(TrackerIoConfigError) as excinfo:
            read_tools_for("jira")
        assert excinfo.value.reason is TrackerIoReason.TRACKER_UNSUPPORTED

    def test_a_binding_supplies_read_tools_for_an_unsupported_system(self) -> None:
        tickets = bindings_linear_mcp(tools=LINEAR_RENAMED_TOOLS).tickets
        assert read_tools_for("jira", tickets, CODEX_BACKEND) == (
            "linear_get_issue",
            "linear_list_comments",
        )


def test_app_plan_only_enables_issue_reads(tmp_path: Path) -> None:
    argv = build_plan_argv(
        schema_path=tmp_path / "schema",
        output_path=tmp_path / "out",
        model=None,
        reasoning_effort=None,
        mcp_server="asdk_app_example",
        read_tools=("linear_get_issue", "linear_list_comments"),
        other_servers=("other",),
    )
    assert (
        'apps.asdk_app_example.tools={"linear.get_issue"={enabled=true},"linear.list_comments"={enabled=true}}'
        in argv
    )
    assert "apps.asdk_app_example.default_tools_enabled=false" in argv
    assert "apps._default.enabled=false" in argv
    assert "mcp_servers.other.enabled=false" in argv
    assert not any("mcp_servers.asdk_app_example" in arg for arg in argv)


def test_app_requires_explicit_tool_names() -> None:
    tickets = bindings_linear_mcp(server="asdk_app_example").tickets
    with pytest.raises(TrackerIoConfigError, match=r"tools\.get"):
        read_tools_for(TRACKER_LINEAR, tickets)


def test_declared_server_wins_over_app_prefix(tmp_path: Path) -> None:
    argv = _argv(
        tmp_path,
        tracker=TRACKER_LINEAR,
        mcp_server="asdk_app_example",
        other_servers=("asdk_app_example",),
    )
    assert (
        'mcp_servers.asdk_app_example.enabled_tools=["get_issue","list_comments"]'
        in argv
    )
