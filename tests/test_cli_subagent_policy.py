"""Tests for the ``cw agent-spawn-pre`` spawn policy (#2688).

:mod:`cw.cli._subagent_policy` refuses one spawn shape in a headless dispatch
worker: a spawn that sets a non-blank ``name``. The fork and omitted-type
refusals of #2211 were removed by #4596 (RFC 0028 G1); the stage docs still
advise against both shapes. Everything else fails open.

Payload fixtures here are derived from the **real** captured ``PreToolUse``
payload in ``tests/test_cli_agent_spawn_stamp.py`` by mutating only
``tool_input.subagent_type`` — the one field under test. The base capture's
shape (including the keys the handler ignores) is preserved rather than
hand-authored.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.cli._subagent_policy import classify_spawn
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.stop_hook_context import (
    _headless_worktree,
    _write_global_toggle,
    _write_hook_context_file,
)
from tests.test_cli_agent_spawn_stamp import _PRE_PAYLOAD, _pre_tool_input

if TYPE_CHECKING:
    from pathlib import Path

_ABSENT = object()


def _spawn_payload(
    cwd: Path, subagent_type: object = _ABSENT, *, name: object = _ABSENT
) -> dict[str, object]:
    """Return the real capture rebased on *cwd*, with *subagent_type* applied.

    ``_ABSENT`` deletes the key entirely — the "spawned with no type named at
    all" shape, which is distinct from a present-but-blank value.

    *name* (#2688), when not ``_ABSENT``, sets the top-level
    ``tool_input["name"]`` an addressable (teammate) spawn carries. The base
    capture has no ``name`` key, so the default leaves the payload unchanged.
    The shape is the observed one: redacted operator transcripts show
    ``"subagent_type":"general-purpose","name":"impl-44"`` as siblings.
    """
    tool_input = _pre_tool_input()
    if subagent_type is _ABSENT:
        del tool_input["subagent_type"]
    else:
        tool_input["subagent_type"] = subagent_type
    if name is not _ABSENT:
        tool_input["name"] = name
    return {**_PRE_PAYLOAD, "cwd": str(cwd), "tool_input": tool_input}


# The redacted rendering of the observed transcript shape
# ``"subagent_type":"general-purpose","name":"impl-44"`` (#2688).
_TEAMMATE_TYPE = "general-purpose"
_TEAMMATE_NAME = "impl-2688"


class TestClassifySpawn:
    """The decision table, in a headless, guard-enabled worker."""

    @pytest.mark.parametrize(
        "subagent_type",
        ["fork", "FORK", "", None, _ABSENT, 7, "general-purpose", "Read Only Helper"],
    )
    def test_no_subagent_type_is_refused(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        subagent_type: object,
    ) -> None:
        """#4596: fork, blank, omitted, null and odd types all allow silently."""
        worktree = _headless_worktree(tmp_path)

        assert classify_spawn(_spawn_payload(worktree, subagent_type)) is None
        assert capsys.readouterr().err == ""

    def test_non_agent_tool_name_yields_no_verdict(self, tmp_path: Path) -> None:
        """Belt-and-braces: the matcher already scopes this to Agent/Task."""
        worktree = _headless_worktree(tmp_path)
        payload = {
            **_spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME),
            "tool_name": "Bash",
        }

        assert classify_spawn(payload) is None

    def test_malformed_tool_input_warns_and_allows(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unexpected payload shape fails open, loudly (#1946's idiom)."""
        worktree = _headless_worktree(tmp_path)
        payload = {**_spawn_payload(worktree, "fork"), "tool_input": "not-a-dict"}

        assert classify_spawn(payload) is None
        assert "tool_input is str, expected dict" in capsys.readouterr().err

    def test_none_payload_yields_no_verdict(self) -> None:
        """Unreadable stdin upstream must not become a block."""
        assert classify_spawn(None) is None

    @pytest.mark.parametrize("name", [_ABSENT, "", None, 7])
    def test_an_allowed_spawn_does_not_read_the_config(
        self, tmp_path: Path, tmp_config_dir: Path, name: object
    ) -> None:
        """A config that does not load must not cost the spawn its stamp."""
        _write_global_toggle(tmp_config_dir, "not_a_setting", "true")
        worktree = _headless_worktree(tmp_path)

        assert classify_spawn(_spawn_payload(worktree, name=name)) is None


class TestClassifyNamedSpawn:
    """#2688: a spawn that sets ``name`` is an addressable in-process teammate.

    It goes idle instead of returning, stays registered in the Stop hook's
    ``background_tasks``, and strands the worker's session — so a headless
    worker refuses it, whatever the ``subagent_type``.
    """

    def test_named_spawn_is_denied(self, tmp_path: Path) -> None:
        worktree = _headless_worktree(tmp_path)

        reason = classify_spawn(
            _spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME)
        )

        assert reason is not None
        assert "BLOCKED (#2688)" in reason
        assert "WITHOUT `name`" in reason
        assert "subagent_spawn_guard_enabled" in reason

    def test_named_reason_ends_with_the_kill_switch_sentence(
        self, tmp_path: Path
    ) -> None:
        worktree = _headless_worktree(tmp_path)

        reason = classify_spawn(
            _spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME)
        )

        assert reason is not None
        last_line = reason.splitlines()[-1]
        assert last_line.startswith(
            "False positive? Disable via subagent_spawn_guard_enabled: false"
        )
        assert last_line.endswith("see CONFIG_REFERENCE.md.")

    def test_task_tool_name_with_name_is_denied(self, tmp_path: Path) -> None:
        worktree = _headless_worktree(tmp_path)
        payload = {
            **_spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME),
            "tool_name": "Task",
        }

        reason = classify_spawn(payload)

        assert reason is not None
        assert "#2688" in reason

    @pytest.mark.parametrize("name", ["", "   ", "\t\n", None])
    def test_blank_or_null_name_allows(self, tmp_path: Path, name: object) -> None:
        """Only a non-blank string names a teammate; anything emptier allows."""
        worktree = _headless_worktree(tmp_path)

        assert (
            classify_spawn(_spawn_payload(worktree, _TEAMMATE_TYPE, name=name)) is None
        )

    def test_non_string_name_warns_and_allows(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unexpected ``name`` shape fails open, loudly."""
        worktree = _headless_worktree(tmp_path)

        assert classify_spawn(_spawn_payload(worktree, _TEAMMATE_TYPE, name=7)) is None
        assert "tool_input.name" in capsys.readouterr().err

    @pytest.mark.parametrize("subagent_type", ["fork", "", _ABSENT, None, 7, "Explore"])
    def test_named_spawn_is_denied_whatever_its_type(
        self, tmp_path: Path, subagent_type: object
    ) -> None:
        worktree = _headless_worktree(tmp_path)

        reason = classify_spawn(
            _spawn_payload(worktree, subagent_type, name=_TEAMMATE_NAME)
        )

        assert reason is not None
        assert "#2688" in reason
        assert "#2211" not in reason

    def test_disabled_guard_allows_a_named_spawn(
        self, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        _write_global_toggle(tmp_config_dir, "subagent_spawn_guard_enabled", "false")
        worktree = _headless_worktree(tmp_path)

        assert (
            classify_spawn(
                _spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME)
            )
            is None
        )

    def test_per_lane_override_allows_a_named_spawn(
        self, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        """The guard-off canary lane (#2710) is exactly this configuration."""
        write_clients_yaml(
            ClientSpec(
                "client-a",
                tmp_config_dir / "ws",
                lanes=[{"name": "canary", "subagent_spawn_guard_enabled": False}],
            ),
            ensure_workspaces=True,
        )
        worktree = tmp_path / "wt"
        worktree.mkdir()
        _write_hook_context_file(worktree, lane="canary", headless=True)

        assert (
            classify_spawn(
                _spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME)
            )
            is None
        )

    def test_interactive_worker_allows_a_named_spawn(self, tmp_path: Path) -> None:
        worktree = tmp_path / "interactive"
        worktree.mkdir()
        _write_hook_context_file(worktree, headless=False)

        assert (
            classify_spawn(
                _spawn_payload(worktree, _TEAMMATE_TYPE, name=_TEAMMATE_NAME)
            )
            is None
        )

    def test_no_context_allows_a_named_spawn(self, ancestor_free_dir: Path) -> None:
        bare = ancestor_free_dir / "bare"

        assert (
            classify_spawn(_spawn_payload(bare, _TEAMMATE_TYPE, name=_TEAMMATE_NAME))
            is None
        )
