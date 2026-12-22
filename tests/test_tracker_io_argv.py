"""Tests for cw.tracker_io._argv: the MCP-allowlisted ``codex exec`` argv (#3057)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.models.capabilities import ToolNarrowing
from cw.models.orchestrator_config.constants import CODEX_BACKEND
from cw.tracker import TRACKER_LINEAR
from cw.tracker_io import (
    TRACKER_COMMENT_TOOLS,
    TrackerIoConfigError,
    TrackerIoReason,
    TurnKind,
    build_tracker_io_argv,
    comment_tools_for,
    turn_tools,
)
from tests._shared.bindings_builders import LINEAR_RENAMED_TOOLS, bindings_linear_mcp

_SCHEMA = Path("/scratch/schema.json")
_OUT = Path("/scratch/result.json")
_ALLOWLIST = '["create_comment","list_comments"]'


def _argv(
    server: str = "linear",
    tracker: str = TRACKER_LINEAR,
    other_servers: tuple[str, ...] = (),
) -> list[str]:
    return build_tracker_io_argv(
        server=server,
        tools=comment_tools_for(tracker),
        schema_path=_SCHEMA,
        output_path=_OUT,
        other_servers=other_servers,
    )


def test_exact_argv() -> None:
    assert _argv(other_servers=("github", "linear", "notion")) == [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--json",
        "--ephemeral",
        "-c",
        "model_reasoning_effort=low",
        "-c",
        f"mcp_servers.linear.enabled_tools={_ALLOWLIST}",
        "-c",
        "mcp_servers.github.enabled=false",
        "-c",
        "mcp_servers.notion.enabled=false",
        "--output-schema",
        str(_SCHEMA),
        "-o",
        str(_OUT),
    ]


def test_user_config_is_not_ignored() -> None:
    """The MCP server definition lives in ~/.codex/config.toml."""
    assert "--ignore-user-config" not in _argv()


def test_inherit_codex_approval_policy() -> None:
    argv = _argv()
    assert not any(a.startswith("approval_policy=") for a in argv)
    assert "--sandbox" not in argv


def test_only_the_named_server_gets_an_allowlist() -> None:
    argv = _argv(other_servers=("github",))
    overrides = [a for a in argv if "enabled_tools" in a]
    assert overrides == [f"mcp_servers.linear.enabled_tools={_ALLOWLIST}"]


@pytest.mark.parametrize(
    "forbidden", ["get_issue", "update_comment", "delete_comment", "save_"]
)
def test_no_other_tool_name_appears(forbidden: str) -> None:
    assert not any(forbidden in a for a in _argv(other_servers=("github",)))


def test_other_servers_are_disabled_and_the_target_never() -> None:
    argv = _argv(other_servers=("linear", "a", "b", "a"))
    disabled = [a for a in argv if a.endswith(".enabled=false")]
    assert disabled == ["mcp_servers.a.enabled=false", "mcp_servers.b.enabled=false"]


def test_unexpressible_other_server_fails_closed() -> None:
    """A declared name with a dot cannot be left enabled on the turn."""
    with pytest.raises(TrackerIoConfigError) as info:
        _argv(other_servers=("bad.name", "ok"))
    assert info.value.reason is TrackerIoReason.MCP_SERVER_UNNAMED


@pytest.mark.parametrize("server", ["lin.ear", "lin ear", "", "linear\n"])
def test_invalid_server_name_raises(server: str) -> None:
    with pytest.raises(TrackerIoConfigError) as info:
        _argv(server=server)
    assert info.value.reason is TrackerIoReason.MCP_SERVER_UNNAMED


def test_unsupported_tracker_raises() -> None:
    with pytest.raises(TrackerIoConfigError) as info:
        _argv(tracker="jira")
    assert info.value.reason is TrackerIoReason.TRACKER_UNSUPPORTED
    assert "jira" in str(info.value)


def test_comment_tools_for_linear() -> None:
    assert comment_tools_for(TRACKER_LINEAR) == ("create_comment", "list_comments")
    assert dict(TRACKER_COMMENT_TOOLS) == {TRACKER_LINEAR: comment_tools_for("linear")}


def test_build_is_deterministic() -> None:
    assert _argv(other_servers=("x",)) == _argv(other_servers=("x",))


class TestResolvedTicketTools:
    """Binding tool names reach the allowlist; the table is the default (#3703)."""

    def test_default_tools_are_the_table_for_linear(self) -> None:
        assert comment_tools_for(TRACKER_LINEAR) == ("create_comment", "list_comments")

    def test_renamed_bound_tools_reach_the_allowlist(self) -> None:
        tickets = bindings_linear_mcp(tools=LINEAR_RENAMED_TOOLS).tickets
        tools = comment_tools_for(TRACKER_LINEAR, tickets, CODEX_BACKEND)
        assert tools == ("linear_save_comment", "linear_list_comments")
        argv = build_tracker_io_argv(
            server="linear",
            tools=tools,
            schema_path=_SCHEMA,
            output_path=_OUT,
            other_servers=(),
        )
        assert (
            'mcp_servers.linear.enabled_tools=["linear_save_comment",'
            '"linear_list_comments"]'
        ) in argv

    def test_unsupported_tracker_without_a_binding_raises(self) -> None:
        with pytest.raises(TrackerIoConfigError) as excinfo:
            comment_tools_for("jira")
        assert excinfo.value.reason is TrackerIoReason.TRACKER_UNSUPPORTED

    def test_a_binding_supplies_tools_for_an_unsupported_system(self) -> None:
        tickets = bindings_linear_mcp(tools=LINEAR_RENAMED_TOOLS).tickets
        assert comment_tools_for("jira", tickets, CODEX_BACKEND) == (
            "linear_save_comment",
            "linear_list_comments",
        )


class TestRefreshTurnKind:
    """The T2b read turn: allowlist is the get and list tools only (#3760)."""

    _POST = ("create_comment", "list_comments")

    def test_refresh_kind_value(self) -> None:
        assert TurnKind.REFRESH == "refresh"

    def test_refresh_allowlist_is_get_and_list(self) -> None:
        tools = turn_tools(TurnKind.REFRESH, self._POST, get_tool="get_issue")
        assert tools == ("get_issue", "list_comments")

    def test_refresh_without_a_get_tool_raises(self) -> None:
        with pytest.raises(ValueError, match="get tool"):
            turn_tools(TurnKind.REFRESH, self._POST)

    def test_post_and_verify_are_unchanged(self) -> None:
        assert turn_tools(TurnKind.POST, self._POST) == self._POST
        assert turn_tools(TurnKind.VERIFY, self._POST) == ("list_comments",)
        assert turn_tools(TurnKind.POST, self._POST, get_tool="g") == self._POST
        assert turn_tools(TurnKind.VERIFY, self._POST, get_tool="g") == (
            "list_comments",
        )

    def test_per_tool_argv_carries_the_two_read_tools(self) -> None:
        argv = build_tracker_io_argv(
            server="linear",
            tools=turn_tools(TurnKind.REFRESH, self._POST, get_tool="get_issue"),
            schema_path=_SCHEMA,
            output_path=_OUT,
            other_servers=(),
        )
        assert 'mcp_servers.linear.enabled_tools=["get_issue","list_comments"]' in argv
        assert "create_comment" not in " ".join(argv)

    def test_per_server_argv_inherits_app_permissions(self) -> None:
        argv = build_tracker_io_argv(
            server="linear",
            tools=turn_tools(TurnKind.REFRESH, self._POST, get_tool="get_issue"),
            schema_path=_SCHEMA,
            output_path=_OUT,
            other_servers=(),
            narrowing=ToolNarrowing.PER_SERVER,
        )
        assert "apps.linear.default_tools_enabled=true" not in argv
        assert "enabled_tools" not in " ".join(argv)


@pytest.mark.parametrize("scope", [ToolNarrowing.PER_TOOL, ToolNarrowing.PER_SERVER])
def test_app_comment_turn_uses_only_requested_tools(scope: ToolNarrowing) -> None:
    argv = build_tracker_io_argv(
        server="asdk_app_example",
        tools=("linear_save_comment", "linear_list_comments"),
        schema_path=_SCHEMA,
        output_path=_OUT,
        other_servers=(),
        narrowing=scope,
    )
    assert (
        'apps.asdk_app_example.tools={"linear.save_comment"={enabled=true},"linear.list_comments"={enabled=true}}'
        in argv
    )
    assert "apps.asdk_app_example.default_tools_enabled=false" in argv
    assert not any("mcp_servers.asdk_app_example" in arg for arg in argv)


def test_turn_cannot_expand_user_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.linear]\nenabled_tools=["list_comments"]'
    )
    with pytest.raises(TrackerIoConfigError) as exc:
        _argv()
    assert exc.value.reason is TrackerIoReason.TRACKER_MCP_NOT_ENABLED
