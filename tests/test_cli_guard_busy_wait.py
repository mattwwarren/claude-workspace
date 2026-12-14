"""Tests for the ``cw guard-busy-wait`` PreToolUse hook command (#1946).

The guard blocks a Bash tool call (exit 2) when the worker is busy-waiting:
a bare ``true``/``:`` no-op, a bare ``sleep``, the same command repeated
past a configured threshold inside a rolling window, or a ``while``/``until``
loop that calls ``pgrep``/``pidof`` (#3029, foreground and backgrounded alike).
Every other outcome -- a substantive command, a backgrounded call that is not
such a loop, a missing/malformed context, an unreadable stdin, a disabled
guard -- is a best-effort no-op (exit 0), so a broken hook never wedges every
Bash call in every worker.

**Fixture provenance (#1946 R1).** ``_BASH_PRE_PAYLOAD`` below is NOT a
capture. Its *envelope* keys (``session_id``, ``transcript_path``, ``cwd``,
``prompt_id``, ``permission_mode``, ``hook_event_name``, ``tool_use_id``)
are copied from the real captured ``PreToolUse`` payload in
``tests/test_cli_agent_spawn_stamp.py`` (``_PRE_PAYLOAD``, captured
2026-08-12 against Claude Code via a temporary catch-all hook in a live
dispatch worktree). That capture also establishes that ``tool_input`` is a
flat dict of the tool's own parameter names and that ``run_in_background``
is a genuine key inside it for at least one tool. The Bash-specific
``tool_input`` field names (``command``, ``run_in_background``) are
**inferred, not captured** -- no Bash-tool PreToolUse payload exists in this
repo. The production handler therefore reads every field defensively and
emits a loud one-line warning when the shape does not match, so a wrong
inference degrades to "guard does not fire, and says so on every call"
rather than "guard silently never fires."
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from freezegun import freeze_time

from cw.cli import main
from cw.cli.guard_busy_wait import (
    _BUSY_WAIT_COMMAND_HASH_KEY,
    _BUSY_WAIT_HISTORY_MAXLEN,
    _BUSY_WAIT_RECENT_COMMANDS_KEY,
    _BUSY_WAIT_STATE_KEY,
    _classify_command,
    _GuardSettings,
    _hash_command,
)
from cw.config import orchestrator_config_file
from cw.events import read_events
from cw.models import HOOK_CONTEXT_RELATIVE_PATH, OrchestratorEventType
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.stop_hook_context import (
    _hold_context_lock,
    _invoke_hook_command,
    _write_hook_context_file,
)

if TYPE_CHECKING:
    from pathlib import Path

_BLOCK_EXIT = 2

# See the module docstring for the captured-vs-inferred split. Only ``cwd``
# and the two ``tool_input`` fields are varied per-test; every other key is
# preserved from the captured envelope so the fixture keeps the shape
# production actually delivers.
_BASH_PRE_PAYLOAD: dict[str, object] = {
    "session_id": "00000000-0000-0000-0000-000000000000",
    "transcript_path": "/home/redacted/.claude/projects/-redacted/redacted.jsonl",
    "cwd": "/redacted",
    "prompt_id": "00000000-0000-0000-0000-000000000001",
    "permission_mode": "auto",
    "hook_event_name": "PreToolUse",
    "tool_name": "Bash",
    "tool_input": {
        "command": "true",
        "run_in_background": False,
    },
    "tool_use_id": "toolu_0000000000000000000000",
}


def _payload(
    cwd: Path, command: object = "true", *, run_in_background: object = False
) -> dict[str, object]:
    """Return the Bash payload pointed at *cwd* carrying *command*."""
    return {
        **_BASH_PRE_PAYLOAD,
        "cwd": str(cwd),
        "tool_input": {"command": command, "run_in_background": run_in_background},
    }


def _worktree(tmp_path: Path, name: str = "wt", lane: str | None = None) -> Path:
    """Create a worktree carrying a freshly-written cw-context.json."""
    worktree = tmp_path / name
    worktree.mkdir()
    _write_hook_context_file(worktree, lane=lane)
    return worktree


def _invoke(cwd: Path, command: object = "true", **kwargs: Any) -> Any:
    return _invoke_hook_command("guard-busy-wait", _payload(cwd, command, **kwargs))


def _state(worktree: Path) -> dict[str, Any]:
    """Return the guard's on-disk state block (empty dict when absent)."""
    context = json.loads(
        (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    block = context.get(_BUSY_WAIT_STATE_KEY, {})
    assert isinstance(block, dict)
    return block


def _recent(worktree: Path) -> list[dict[str, Any]]:
    entries = _state(worktree).get(_BUSY_WAIT_RECENT_COMMANDS_KEY, [])
    assert isinstance(entries, list)
    return entries


def _blocked_events() -> list[Any]:
    return read_events(
        event_types=[OrchestratorEventType.GUARD_BUSY_WAIT_BLOCKED],
    )


def _write_lane_client(tmp_path: Path, **lane_fields: object) -> None:
    """Write a clients.yaml declaring ``client-a`` with one configured lane."""
    write_clients_yaml(
        ClientSpec(
            "client-a", tmp_path / "ws", lanes=[{"name": "fast", **lane_fields}]
        ),
        ensure_workspaces=True,
    )


# ---------------------------------------------------------------------------
# Core classification
# ---------------------------------------------------------------------------


def test_blocks_bare_true(tmp_path: Path) -> None:
    """A bare ``true`` no-op is rejected on the first call."""
    worktree = _worktree(tmp_path)
    result = _invoke(worktree, "true")

    assert result.exit_code == _BLOCK_EXIT
    assert "#1946" in result.output
    assert "busy-wait" in result.output
    assert f"command_hash={_hash_command('true')}" in result.output


def test_blocks_bare_colon_noop(tmp_path: Path) -> None:
    """A bare ``:`` no-op is rejected."""
    worktree = _worktree(tmp_path)
    assert _invoke(worktree, ":").exit_code == _BLOCK_EXIT


def test_blocks_bare_sleep(tmp_path: Path) -> None:
    """A bare ``sleep N`` with no follow-on work is rejected."""
    worktree = _worktree(tmp_path)
    assert _invoke(worktree, "sleep 30").exit_code == _BLOCK_EXIT


def test_allows_sleep_inside_substantive_script(tmp_path: Path) -> None:
    """``sleep`` chained to real work is not a busy-wait -- allowed."""
    worktree = _worktree(tmp_path)
    assert _invoke(worktree, "sleep 5 && ./run_tests.sh").exit_code == 0


def test_allows_run_in_background_true_even_for_noop_command(tmp_path: Path) -> None:
    """A backgrounded call never holds the turn open -- exempt."""
    worktree = _worktree(tmp_path)
    assert _invoke(worktree, "true", run_in_background=True).exit_code == 0


def test_background_call_resolves_no_config_and_leaves_no_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2229: a well-formed backgrounded call returns before any config read.

    A ``run_in_background: true`` call is allowed whether the guard is enabled
    or not, so resolving settings first is pure overhead (~1.5 ms for the
    orchestrator config, ~4 ms more for ``clients.yaml`` when the context names
    a client and lane). It also leaves no trace: no ``busy_wait_guard`` block
    is written and no default ``orchestrator.yaml`` is created. The foreground
    control proves the counting spies really sit on the resolution path.
    """
    import cw.cli._hook_io as hook_io
    import cw.cli.guard_busy_wait as guard

    calls = {"orchestrator": 0, "clients": 0}
    real_orchestrator = guard.load_orchestrator_config
    # The lane lookup is the shared _hook_io.find_lane_config, so that is
    # where clients.yaml is read.
    real_clients = hook_io.load_clients

    def _count_orchestrator() -> Any:
        calls["orchestrator"] += 1
        return real_orchestrator()

    def _count_clients() -> Any:
        calls["clients"] += 1
        return real_clients()

    monkeypatch.setattr(guard, "load_orchestrator_config", _count_orchestrator)
    monkeypatch.setattr(hook_io, "load_clients", _count_clients)
    worktree = _worktree(tmp_path, lane="fast")

    result = _invoke(worktree, "true", run_in_background=True)

    assert result.exit_code == 0
    assert calls == {"orchestrator": 0, "clients": 0}
    assert _state(worktree) == {}
    assert not orchestrator_config_file().exists()

    assert _invoke(worktree, "echo hi").exit_code == 0
    assert calls == {"orchestrator": 1, "clients": 1}


def test_background_call_with_non_string_command_still_warns(tmp_path: Path) -> None:
    """The pre-gate must not swallow the shape warning (#1946 R1).

    ``run_in_background: true`` with a non-str ``command`` is not the exact
    shape the pre-gate exempts, so it falls through to the shared extractor,
    which still warns loudly and fails open.
    """
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, 123, run_in_background=True)

    assert result.exit_code == 0
    assert "WARN" in result.output
    assert "command is int" in result.output


def test_blocks_identical_command_repeated_n_times_in_window(tmp_path: Path) -> None:
    """The default threshold (3) blocks the third identical call in-window."""
    worktree = _worktree(tmp_path)

    assert _invoke(worktree, "git status").exit_code == 0
    assert _invoke(worktree, "git status").exit_code == 0
    assert _invoke(worktree, "git status").exit_code == _BLOCK_EXIT


def test_allows_identical_command_outside_window(tmp_path: Path) -> None:
    """Entries older than the resolved window are pruned before counting."""
    worktree = _worktree(tmp_path)

    with freeze_time("2026-08-20T12:00:00+00:00"):
        assert _invoke(worktree, "git status").exit_code == 0
        assert _invoke(worktree, "git status").exit_code == 0
    with freeze_time("2026-08-20T12:10:00+00:00"):
        assert _invoke(worktree, "git status").exit_code == 0


def test_allows_distinct_status_commands(tmp_path: Path) -> None:
    """Distinct commands never accumulate toward one another's threshold."""
    worktree = _worktree(tmp_path)

    for command in ("git status", "git log -1", "git diff --stat"):
        assert _invoke(worktree, command).exit_code == 0


def test_regression_9441b655_shape_blocks_on_first_call(tmp_path: Path) -> None:
    """The incident shape (repeated bare ``true``) trips immediately."""
    worktree = _worktree(tmp_path)

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT
    assert _recent(worktree) == []


# ---------------------------------------------------------------------------
# Fail-open parity with cw guard-cwd
# ---------------------------------------------------------------------------


def test_noop_on_missing_tool_input(tmp_path: Path) -> None:
    """A payload with no ``tool_input`` at all is unclassifiable -- exit 0."""
    worktree = _worktree(tmp_path)
    payload = {**_BASH_PRE_PAYLOAD, "cwd": str(worktree)}
    del payload["tool_input"]

    assert _invoke_hook_command("guard-busy-wait", payload).exit_code == 0


def test_noop_on_non_bash_command_key(tmp_path: Path) -> None:
    """``tool_input`` present but carrying no ``command`` key -- exit 0."""
    worktree = _worktree(tmp_path)
    payload = {
        **_BASH_PRE_PAYLOAD,
        "cwd": str(worktree),
        "tool_input": {"description": "no command here"},
    }

    assert _invoke_hook_command("guard-busy-wait", payload).exit_code == 0


def test_noop_on_malformed_stdin() -> None:
    """Non-JSON stdin -> exit 0."""
    result = CliRunner().invoke(main, ["guard-busy-wait"], input="not json at all")
    assert result.exit_code == 0


def test_noop_on_empty_stdin() -> None:
    """Empty stdin -> exit 0."""
    result = CliRunner().invoke(main, ["guard-busy-wait"], input="")
    assert result.exit_code == 0


def test_noop_on_context_read_failure(tmp_path: Path) -> None:
    """A missing cw-context.json is not a reason to block -- exit 0.

    The bare-no-op rules do not need state, but a worktree with no context
    also has no client/lane to resolve config from, so the guard must fall
    through to the global default and still write nothing.
    """
    bare = tmp_path / "bare"
    bare.mkdir()

    assert _invoke(bare, "git status").exit_code == 0
    assert not (bare / HOOK_CONTEXT_RELATIVE_PATH).exists()


def test_noop_on_lock_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held per-worktree lock exhausts the retry budget and fails open.

    Patches ``cw._hook_context._LOCK_TIMEOUT_SECS_DEFAULT`` where it is
    *defined* -- ``_context_lock`` reads that module-global, so patching a
    re-exported copy would silently be a no-op (#1947).
    """
    monkeypatch.setattr(
        "cw._hook_context._LOCK_TIMEOUT_SECS_DEFAULT", 0.05, raising=True
    )
    worktree = _worktree(tmp_path)

    with _hold_context_lock(worktree):
        for _ in range(5):
            assert _invoke(worktree, "git status").exit_code == 0

    assert _recent(worktree) == []


def test_survives_unexpected_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash inside classification is swallowed -> exit 0."""

    def _boom() -> object:
        msg = "unexpected"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.cli.guard_busy_wait._classify", _boom)
    result = CliRunner().invoke(
        main, ["guard-busy-wait"], input=json.dumps({"cwd": "/x"})
    )
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# R7 -- hashed state, never raw command text
# ---------------------------------------------------------------------------


def test_state_written_atomically_and_pruned(tmp_path: Path) -> None:
    """Rolling-window state is capped and stores hashes, not raw text."""
    worktree = _worktree(tmp_path)

    for index in range(_BUSY_WAIT_HISTORY_MAXLEN + 5):
        assert _invoke(worktree, f"echo distinct-{index}").exit_code == 0

    entries = _recent(worktree)
    assert len(entries) <= _BUSY_WAIT_HISTORY_MAXLEN
    assert all(_BUSY_WAIT_COMMAND_HASH_KEY in entry for entry in entries)
    assert all("command" not in entry for entry in entries)


def test_state_never_stores_raw_command_text(tmp_path: Path) -> None:
    """A secret-bearing command leaves no plaintext trace in cw-context.json."""
    worktree = _worktree(tmp_path)
    command = 'curl -H "Authorization: Bearer sekrit123" https://example.com'

    assert _invoke(worktree, command).exit_code == 0
    assert _invoke(worktree, command).exit_code == 0

    raw = (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "sekrit123" not in raw
    assert command not in raw
    assert _hash_command(command) in raw


def test_hash_command_normalizes_whitespace() -> None:
    """Whitespace-equivalent commands hash identically; distinct ones do not."""
    assert _hash_command("git status") == _hash_command("git   status")
    assert _hash_command("git status") == _hash_command("  git status  ")
    assert _hash_command("git status") != _hash_command("git log")


# ---------------------------------------------------------------------------
# R8 -- observable block record
# ---------------------------------------------------------------------------


def test_block_emits_guard_busy_wait_blocked_event(tmp_path: Path) -> None:
    """A block records exactly one durable bus event naming reason + hash.

    Also asserts the ``lane``/``correlation_id`` fields docs/events.md
    documents as part of the payload/correlation contract -- stamped from
    ``cw-context.json``'s ``"lane"`` key (#1946) and ``session_id``
    respectively, neither of which was previously asserted anywhere.
    """
    worktree = _worktree(tmp_path, lane="fast")

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT

    events = _blocked_events()
    assert len(events) == 1
    payload = events[0].payload
    assert payload["reason"] == "bare_noop"
    assert payload["command_hash"] == _hash_command("true")
    assert payload["client"] == "client-a"
    assert payload["lane"] == "fast"
    assert events[0].correlation_id == "sess940g"


def test_repeat_block_event_carries_threshold_and_window(tmp_path: Path) -> None:
    """The repeat-threshold reason carries the resolved numbers it tripped."""
    worktree = _worktree(tmp_path)

    for _ in range(2):
        assert _invoke(worktree, "git status").exit_code == 0
    assert _invoke(worktree, "git status").exit_code == _BLOCK_EXIT

    events = _blocked_events()
    assert len(events) == 1
    assert events[0].payload["reason"] == "repeat_threshold"
    assert events[0].payload["repeat_threshold"] == 3
    assert events[0].payload["window_seconds"] == 300


def test_allow_emits_no_event(tmp_path: Path) -> None:
    """A non-blocking call records zero guard.busy_wait_blocked events."""
    worktree = _worktree(tmp_path)

    assert _invoke(worktree, "./run_tests.sh").exit_code == 0
    assert _blocked_events() == []


def test_block_record_event_failure_does_not_suppress_the_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken event bus must never turn a detected busy-wait into an allow."""

    def _boom(*_args: object, **_kwargs: object) -> object:
        msg = "inbox unwritable"
        raise OSError(msg)

    monkeypatch.setattr("cw.cli.guard_busy_wait.record_event", _boom)
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, "true")

    assert result.exit_code == _BLOCK_EXIT
    assert "#1946" in result.output


def test_block_message_names_guard_threshold_and_hash(tmp_path: Path) -> None:
    """The stderr record names the guard, the threshold, and the hash (R8)."""
    worktree = _worktree(tmp_path)

    for _ in range(2):
        assert _invoke(worktree, "git status").exit_code == 0
    result = _invoke(worktree, "git status")

    assert result.exit_code == _BLOCK_EXIT
    assert "guard-busy-wait" in result.output
    assert "threshold=3/300s" in result.output
    assert f"command_hash={_hash_command('git status')}" in result.output


# ---------------------------------------------------------------------------
# R1 -- defensive tool_input access
# ---------------------------------------------------------------------------


def test_warns_loudly_on_missing_tool_input(tmp_path: Path) -> None:
    """An absent ``tool_input`` is anomalous for a Bash matcher -- warn loudly."""
    worktree = _worktree(tmp_path)
    payload = {**_BASH_PRE_PAYLOAD, "cwd": str(worktree)}
    del payload["tool_input"]

    result = _invoke_hook_command("guard-busy-wait", payload)

    assert result.exit_code == 0
    assert "WARN" in result.output
    assert "guard-busy-wait" in result.output
    assert "#1946" in result.output
    assert "tool_input" in result.output


def test_warns_loudly_on_non_string_command(tmp_path: Path) -> None:
    """A non-string ``tool_input.command`` warns and names the observed type."""
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, 123)

    assert result.exit_code == 0
    assert "WARN" in result.output
    assert "guard-busy-wait" in result.output
    assert "#1946" in result.output
    assert "int" in result.output


def test_warns_loudly_on_non_bool_run_in_background_and_still_classifies(
    tmp_path: Path,
) -> None:
    """A non-bool ``run_in_background`` warns, names the observed type, and the
    conservative branch treats it as ``False`` -- the call is still classified
    (and, for a bare no-op, still blocked) rather than silently skipped."""
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, "true", run_in_background="false")

    assert result.exit_code == _BLOCK_EXIT
    assert "WARN" in result.output
    assert "guard-busy-wait" in result.output
    assert "#1946" in result.output
    assert "run_in_background" in result.output
    assert "str" in result.output


def test_no_warning_on_empty_stdin() -> None:
    """Unreadable stdin is the routine, silent, cross-hook fail-open case."""
    result = CliRunner().invoke(main, ["guard-busy-wait"], input="")

    assert result.exit_code == 0
    assert "WARN" not in result.output


# ---------------------------------------------------------------------------
# Config gate (R6) -- per-lane with global default
# ---------------------------------------------------------------------------


def test_disabled_globally_allows_everything(tmp_path: Path) -> None:
    """``busy_wait_guard_enabled: false`` allows even a repeated bare no-op."""
    orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
    orchestrator_config_file().write_text(
        "busy_wait_guard_enabled: false\n", encoding="utf-8"
    )
    worktree = _worktree(tmp_path)

    for _ in range(4):
        assert _invoke(worktree, "true").exit_code == 0

    context = json.loads(
        (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert _BUSY_WAIT_STATE_KEY not in context


def test_enabled_globally_is_default(tmp_path: Path) -> None:
    """With no override the guard is on -- the unconfigured default is enabled."""
    worktree = _worktree(tmp_path)
    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT


def test_lane_override_disables_when_global_enabled(tmp_path: Path) -> None:
    """A lane opting out wins over the enabled-by-default global."""
    _write_lane_client(tmp_path, busy_wait_guard_enabled=False)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, lane="fast")

    assert _invoke(worktree, "true").exit_code == 0


def test_lane_override_enables_when_global_disabled(tmp_path: Path) -> None:
    """A lane opting in wins over a disabled global -- bidirectional override."""
    orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
    orchestrator_config_file().write_text(
        "busy_wait_guard_enabled: false\n", encoding="utf-8"
    )
    _write_lane_client(tmp_path, busy_wait_guard_enabled=True)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, lane="fast")

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT


def test_lane_overrides_repeat_threshold_and_window(tmp_path: Path) -> None:
    """A lane threshold of 2 blocks on the second occurrence, not the third."""
    _write_lane_client(
        tmp_path,
        busy_wait_guard_repeat_threshold=2,
        busy_wait_guard_window_seconds=120,
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, lane="fast")

    assert _invoke(worktree, "git status").exit_code == 0
    result = _invoke(worktree, "git status")

    assert result.exit_code == _BLOCK_EXIT
    assert "threshold=2/120s" in result.output


def test_missing_lane_key_in_context_falls_back_to_global(tmp_path: Path) -> None:
    """A pre-#1946 context (no ``lane`` key) resolves the global default."""
    _write_lane_client(tmp_path, busy_wait_guard_enabled=False)
    worktree = _worktree(tmp_path)
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = json.loads(context_path.read_text(encoding="utf-8"))
    del context["lane"]
    context_path.write_text(json.dumps(context, indent=2) + "\n", encoding="utf-8")

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT


def test_non_matching_lane_declared_falls_back_to_global(tmp_path: Path) -> None:
    """A client whose declared lanes don't include ours resolves the global."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_clients_yaml(
        ClientSpec(
            "client-a",
            workspace,
            lanes=[
                {"name": "other", "busy_wait_guard_enabled": False},
                {"name": "fast", "busy_wait_guard_enabled": False},
            ],
        )
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, lane="unlisted")

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT


def test_noop_on_non_string_cwd(tmp_path: Path) -> None:
    """A payload whose ``cwd`` is not a string is unclassifiable -- exit 0."""
    payload = {**_BASH_PRE_PAYLOAD, "cwd": 42}

    assert _invoke_hook_command("guard-busy-wait", payload).exit_code == 0


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("not-a-dict", id="non_dict_entry"),
        pytest.param({"command_hash": "abc"}, id="missing_ts"),
        pytest.param({"command_hash": "abc", "ts": 12345}, id="non_string_ts"),
        pytest.param({"command_hash": "abc", "ts": "not-a-timestamp"}, id="bad_ts"),
    ],
)
def test_malformed_window_entries_are_pruned_not_crashed(
    tmp_path: Path, entry: object
) -> None:
    """A hand-edited or corrupted window entry is dropped, never raised on."""
    worktree = _worktree(tmp_path)
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = json.loads(context_path.read_text(encoding="utf-8"))
    context[_BUSY_WAIT_STATE_KEY] = {_BUSY_WAIT_RECENT_COMMANDS_KEY: [entry, entry]}
    context_path.write_text(json.dumps(context, indent=2) + "\n", encoding="utf-8")

    assert _invoke(worktree, "git status").exit_code == 0
    assert [e[_BUSY_WAIT_COMMAND_HASH_KEY] for e in _recent(worktree)] == [
        _hash_command("git status")
    ]


def test_naive_timestamp_entry_is_read_as_utc(tmp_path: Path) -> None:
    """A tz-naive stored timestamp counts, rather than being silently dropped.

    Nothing this code writes is naive, but a context hand-edited by an
    operator diagnosing a false positive plausibly is -- and dropping the
    entry would quietly reset that command's window.
    """
    worktree = _worktree(tmp_path)
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = json.loads(context_path.read_text(encoding="utf-8"))
    command_hash = _hash_command("git status")
    with freeze_time("2026-08-20T12:00:00+00:00"):
        naive = [
            {_BUSY_WAIT_COMMAND_HASH_KEY: command_hash, "ts": "2026-08-20T11:59:00"},
            {_BUSY_WAIT_COMMAND_HASH_KEY: command_hash, "ts": "2026-08-20T11:59:30"},
        ]
        context[_BUSY_WAIT_STATE_KEY] = {_BUSY_WAIT_RECENT_COMMANDS_KEY: naive}
        context_path.write_text(json.dumps(context, indent=2) + "\n", encoding="utf-8")

        assert _invoke(worktree, "git status").exit_code == _BLOCK_EXIT


def test_unknown_client_in_context_falls_back_to_global(tmp_path: Path) -> None:
    """A context naming a client absent from clients.yaml uses the global."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, lane="fast")

    assert _invoke(worktree, "true").exit_code == _BLOCK_EXIT


# ---------------------------------------------------------------------------
# #3029 -- process-scan wait loops (`while`/`until` around pgrep/pidof)
# ---------------------------------------------------------------------------

_INCIDENT_COMMAND = (
    'until ! pgrep -f "pytest tests/ -m not integration" >/dev/null; '
    "do sleep 5; done; echo done"
)

_WAIT_LOOP = "until ! pgrep -f x; do sleep 5; done"
# A ``-c`` script the shell accepts but ``shlex`` cannot tokenise (#4062).
_UNPARSEABLE_SCRIPT = '"cat <<EOF\nit\'s\nEOF"'

_PROCESS_SCAN_REFUSED = [
    pytest.param(_INCIDENT_COMMAND, id="incident-verbatim"),
    pytest.param("while pgrep -f x >/dev/null; do sleep 5; done", id="while-pgrep"),
    pytest.param("while pidof pytest; do sleep 5; done", id="while-pidof"),
    pytest.param(
        "while true; do pgrep -f x || break; sleep 5; done", id="pgrep-in-body"
    ),
    pytest.param(
        "while true; do if ! pgrep -af x; then break; fi; sleep 5; done",
        id="pgrep-in-if",
    ),
    pytest.param(
        'until [ -z "$(pgrep -f x)" ]; do sleep 5; done', id="quoted-substitution"
    ),
    pytest.param(
        "until [ -z $(pgrep -f x) ]; do sleep 5; done", id="unquoted-substitution"
    ),
    pytest.param(
        'until [ -z "$(/usr/bin/pgrep x)" ]; do sleep 5; done',
        id="substitution-absolute-path",
    ),
    pytest.param(
        'until [ -z "`pgrep -f x`" ]; do sleep 5; done', id="quoted-backticks"
    ),
    pytest.param(
        "timeout 600 bash -c 'until ! pgrep -f x; do sleep 5; done'",
        id="bash-c-script",
    ),
    pytest.param('while bash -c "pgrep -f x"; do sleep 5; done', id="loop-around-bash"),
    pytest.param('while eval "pgrep -f x"; do sleep 5; done', id="loop-around-eval"),
    pytest.param("while /usr/bin/pgrep x; do sleep 5; done", id="absolute-pgrep"),
    pytest.param(
        "for i in 1 2; do while pgrep x; do sleep 1; done; done", id="while-in-for"
    ),
    pytest.param(
        "while true; do select a in b; do break; done; pgrep x; sleep 1; done",
        id="pgrep-after-select-closed",
    ),
    pytest.param("until ! pgrep -f x\ndo\n  sleep 5\ndone\necho done", id="multi-line"),
    pytest.param(
        "echo start # note\nuntil ! pgrep -f x; do sleep 5; done",
        id="after-trailing-comment",
    ),
    pytest.param(
        "echo ${#arr[@]}\nuntil ! pgrep -f x; do sleep 5; done", id="after-array-length"
    ),
    pytest.param("echo $#\nuntil ! pgrep -f x; do sleep 5; done", id="after-arg-count"),
    pytest.param(
        "echo hi # don't\nwhile pgrep x; do sleep 5; done",
        id="after-comment-with-apostrophe",
    ),
    pytest.param(
        "until \\\npgrep x; do sleep 1; done", id="backslash-newline-before-pgrep"
    ),
    pytest.param(
        f"bash -o pipefail -c {_UNPARSEABLE_SCRIPT}; {_WAIT_LOOP}",
        id="after-unparseable-script-with-shell-option",
    ),
    pytest.param(
        f"bash -euo pipefail -c {_UNPARSEABLE_SCRIPT}\n{_WAIT_LOOP}",
        id="line-after-unparseable-script",
    ),
    pytest.param(
        f"bash -c -- {_UNPARSEABLE_SCRIPT}; {_WAIT_LOOP}",
        id="after-unparseable-script-past-end-of-options",
    ),
    pytest.param(
        f'bash -c >/dev/null "O\'Reilly"; {_WAIT_LOOP}',
        id="after-unparseable-script-past-redirect",
    ),
    pytest.param(
        f"zsh -coerrexit '{_WAIT_LOOP}' \"O'Reilly\"",
        id="unparseable-alternative-reading",
    ),
    # #4149: a stray quote in a heredoc body must not hide the loop after it.
    pytest.param(
        "cat <<EOF\ndon't\nEOF\nwhile pgrep x; do sleep 5; done",
        id="after-heredoc-with-apostrophe",
    ),
    # Ordering: the body stays inside the loop it was written in.
    pytest.param(
        "while true; do bash <<EOF\npgrep x\nEOF\nsleep 1; done",
        id="heredoc-script-inside-loop",
    ),
    # An unparseable nested script must not end the scan of what follows it.
    pytest.param(
        'cat <<EOF\nbash -c "don\'t"\nEOF\nwhile pgrep x; do sleep 5; done',
        id="after-unparseable-nested-script",
    ),
]

_PROCESS_SCAN_ALLOWED = [
    pytest.param("pgrep -af pytest", id="one-off-pgrep"),
    pytest.param('for p in a b; do pgrep -af "$p"; done', id="for-loop"),
    pytest.param('select p in a b; do pgrep -af "$p"; break; done', id="select-loop"),
    pytest.param(
        'while read -r l; do echo "$l"; done < f; pgrep -af x',
        id="pgrep-after-closed-loop",
    ),
    pytest.param(
        'while read -r p; do echo "$p"; done < <(pgrep -f x)',
        id="pgrep-feeds-loop-input",
    ),
    pytest.param(
        'while kill -0 "$pid" 2>/dev/null; do sleep 5; done', id="kill-0-poll"
    ),
    pytest.param("until [ -f .cw/tmp/rc ]; do sleep 5; done", id="exit-code-file-poll"),
    pytest.param(
        "echo 'until ! pgrep -f x; do sleep 5; done'", id="words-in-quoted-argument"
    ),
    pytest.param("echo hi # until pgrep x; do :; done", id="words-in-comment"),
    pytest.param(
        "while true; do\n  sleep 1  # wait\ndone\npgrep -af x",
        id="commented-loop-then-one-off",
    ),
    pytest.param('echo "unterminated', id="unterminated-quote"),
    pytest.param('while echo "pgrep', id="unterminated-quote-with-pgrep"),
]


@pytest.mark.parametrize("run_in_background", [False, True])
@pytest.mark.parametrize("command", _PROCESS_SCAN_REFUSED)
def test_process_scan_wait_loop_is_refused(
    tmp_path: Path, command: str, run_in_background: bool
) -> None:
    """#3029: a ``while``/``until`` loop on ``pgrep``/``pidof`` is refused, in
    both call modes (a backgrounded shell can be the one that strands)."""
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, command, run_in_background=run_in_background)

    assert result.exit_code == _BLOCK_EXIT, result.output
    assert "#3029" in result.output


@pytest.mark.parametrize("run_in_background", [False, True])
@pytest.mark.parametrize("command", _PROCESS_SCAN_ALLOWED)
def test_process_scan_outside_a_wait_loop_is_allowed(
    tmp_path: Path, command: str, run_in_background: bool
) -> None:
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, command, run_in_background=run_in_background)

    assert result.exit_code == 0, result.output


def test_process_scan_block_event_has_no_threshold_fields(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)

    assert _invoke(worktree, _INCIDENT_COMMAND).exit_code == _BLOCK_EXIT

    events = _blocked_events()
    assert len(events) == 1
    payload = events[0].payload
    assert payload["reason"] == "process_scan_wait"
    assert payload["repeat_threshold"] is None
    assert payload["window_seconds"] is None
    assert payload["command_hash"] == _hash_command(_INCIDENT_COMMAND)


@pytest.mark.parametrize("run_in_background", [False, True])
def test_process_scan_refusal_writes_no_rolling_window_entry(
    tmp_path: Path, run_in_background: bool
) -> None:
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, _INCIDENT_COMMAND, run_in_background=run_in_background)

    assert result.exit_code == _BLOCK_EXIT
    assert _recent(worktree) == []


@pytest.mark.parametrize("run_in_background", [False, True])
def test_process_scan_loop_allowed_when_guard_disabled_globally(
    tmp_path: Path, run_in_background: bool
) -> None:
    orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
    orchestrator_config_file().write_text(
        "busy_wait_guard_enabled: false\n", encoding="utf-8"
    )
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, _INCIDENT_COMMAND, run_in_background=run_in_background)

    assert result.exit_code == 0
    assert _blocked_events() == []


@pytest.mark.parametrize("run_in_background", [False, True])
def test_process_scan_loop_allowed_when_guard_disabled_for_lane(
    tmp_path: Path, run_in_background: bool
) -> None:
    _write_lane_client(tmp_path, busy_wait_guard_enabled=False)
    worktree = _worktree(tmp_path, lane="fast")

    result = _invoke(worktree, _INCIDENT_COMMAND, run_in_background=run_in_background)

    assert result.exit_code == 0
    assert _blocked_events() == []


def test_command_without_a_scan_tool_name_is_never_tokenised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cheap prefilter keeps the hook off the tokeniser for ordinary calls."""
    import cw.cli.guard_busy_wait as guard

    calls: list[str] = []

    def _spy(command: str) -> list[list[str]]:
        calls.append(command)
        return []

    monkeypatch.setattr(guard, "line_segments", _spy)

    assert not guard._waits_on_process_scan("while true; do sleep 1; done")
    assert calls == []
    assert not guard._waits_on_process_scan("while true; do pgrep x; done")
    assert calls == ["while true; do pgrep x; done"]


def test_unparseable_command_gives_no_process_scan_verdict() -> None:
    """The matcher itself fails open; the hook's outer wrapper is not relied on."""
    from cw.cli.guard_busy_wait import _waits_on_process_scan

    assert _waits_on_process_scan('while echo "pgrep') is False


def test_classify_command_exempts_a_backgrounded_noop_but_not_a_scan_loop(
    tmp_path: Path,
) -> None:
    """The backgrounded-call exemption lives below the process-scan rule.

    ``_classify`` normally returns before a settled backgrounded call gets this
    far, so the ordering is pinned directly on ``_classify_command``.
    """
    settings = _GuardSettings(enabled=True, repeat_threshold=3, window_seconds=300)

    def _verdict(command: str, *, background: bool) -> str | None:
        decision = _classify_command(
            str(tmp_path), command, {}, settings, run_in_background=background
        )
        return None if decision is None else decision.reason

    assert _verdict("true", background=True) is None
    assert _verdict("true", background=False) == "bare_noop"
    assert _verdict(_INCIDENT_COMMAND, background=True) == "process_scan_wait"
    assert _verdict(_INCIDENT_COMMAND, background=False) == "process_scan_wait"


def test_process_scan_block_message_gives_foreground_guidance(tmp_path: Path) -> None:
    """The completion-notification advice is wrong here: the message steers to
    a foreground ``timeout`` call, names #3029 and the new label."""
    worktree = _worktree(tmp_path)

    result = _invoke(worktree, _INCIDENT_COMMAND)

    assert result.exit_code == _BLOCK_EXIT
    assert "#3029" in result.output
    assert "`pgrep`/`pidof` inside a `while`/`until` loop" in result.output
    assert "foreground" in result.output
    assert "gate job" in result.output
    assert "timeout <N>" not in result.output
    assert "ps | grep" in result.output
    assert "Write tool" in result.output
    assert "completion notification" not in result.output
    assert "busy_wait_guard_enabled: false" in result.output


# ---------------------------------------------------------------------------
# #4267: gate job polls are exempt from the repeat rule only
# ---------------------------------------------------------------------------

_GATE_JOB_ID = "0123456789abcdef0123456789abcdef"
_GATE_JOB_POLLS = [
    pytest.param(f"python3 /x/gate_job.py run --job {_GATE_JOB_ID}", id="python3"),
    pytest.param(f"python3 /x/gate_job.py run --job {_GATE_JOB_ID} 2>&1", id="2>&1"),
    pytest.param(
        f"python3 /x/gate_job.py run --job {_GATE_JOB_ID} --wait-only", id="wait-only"
    ),
    pytest.param(f'python3 "$GATE_JOB" run --job {_GATE_JOB_ID}', id="variable"),
    pytest.param(f"${{GATE_JOB}} run --job {_GATE_JOB_ID}", id="braced-bare"),
    pytest.param(
        "python3 /x/gate_job.py run --name tests --command 'uv run pytest'",
        id="start-call",
    ),
    pytest.param(
        "python3 /x/gate_job.py run --name ./gradlew --command './gradlew check'",
        id="path-name",
    ),
    pytest.param(
        "python3 /x/gate_job.py run --name PYTHONPATH=src --command 'pytest'",
        id="assignment-name",
    ),
]


@pytest.mark.parametrize("command", _GATE_JOB_POLLS)
def test_gate_job_poll_repeated_past_the_threshold_is_allowed(
    tmp_path: Path, command: str
) -> None:
    worktree = _worktree(tmp_path)

    codes = [_invoke(worktree, command).exit_code for _ in range(5)]

    assert codes == [0] * 5
    assert _recent(worktree) == []
    assert _blocked_events() == []


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            f"python3 /x/gate_job.py run --job {_GATE_JOB_ID}; git status",
            id="then-other",
        ),
        pytest.param(
            f"git status && python3 /x/gate_job.py run --job {_GATE_JOB_ID}",
            id="after-other",
        ),
        pytest.param(f"bash -c 'python3 /x/gate_job.py run --job {_GATE_JOB_ID}'"),
        pytest.param(f"python3 /x/gate_job.py --help run --job {_GATE_JOB_ID}"),
    ],
)
def test_gate_job_chained_with_anything_else_is_not_exempt(
    tmp_path: Path, command: str
) -> None:
    worktree = _worktree(tmp_path)

    codes = [_invoke(worktree, command).exit_code for _ in range(3)]

    assert codes == [0, 0, _BLOCK_EXIT]
    assert (
        "identical command repeated inside the window"
        in _invoke(worktree, command).output
    )


@pytest.mark.parametrize(
    ("inner", "label"),
    [
        ("true", "bare `true`/`:` no-op"),
        (":", "bare `true`/`:` no-op"),
        ("sleep 300", "bare `sleep` with no follow-on work"),
    ],
)
@pytest.mark.parametrize("form", ["--command '{inner}'", "--command='{inner}'"])
def test_gate_job_inner_bare_command_is_blocked(
    tmp_path: Path, inner: str, label: str, form: str
) -> None:
    worktree = _worktree(tmp_path)
    command = "python3 /x/gate_job.py run --name t " + form.format(inner=inner)

    result = _invoke(worktree, command)

    assert result.exit_code == _BLOCK_EXIT
    assert label in result.output


def test_gate_job_inner_process_scan_loop_is_blocked(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)
    command = (
        "python3 /x/gate_job.py run --name t "
        "--command 'while pgrep -f pytest; do sleep 5; done'"
    )

    result = _invoke(worktree, command)

    assert result.exit_code == _BLOCK_EXIT
    assert "#3029" in result.output


def test_gate_job_inner_real_work_is_allowed(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)

    result = _invoke(
        worktree, "python3 /x/gate_job.py run --name t --command 'sleep 5 && make'"
    )

    assert result.exit_code == 0


def test_unparseable_gate_job_command_falls_through_to_the_rules(
    tmp_path: Path,
) -> None:
    worktree = _worktree(tmp_path)
    command = 'python3 /x/gate_job.py run --command "unterminated'

    codes = [_invoke(worktree, command).exit_code for _ in range(3)]

    assert codes == [0, 0, _BLOCK_EXIT]


# ---------------------------------------------------------------------------
# #4268: a lone confirm-job poll is exempt from the repeat rule only
# ---------------------------------------------------------------------------

_CONFIRM_REDIRECTS = ">.cw/confirm-stdout.json 2>.cw/confirm-stderr.txt"
_CONFIRM_JOB_POLLS = [
    pytest.param(
        "cw review converge confirm-job full --ticket-id T-1 -c c "
        f"--job-id {_GATE_JOB_ID} {_CONFIRM_REDIRECTS}",
        id="full-poll",
    ),
    pytest.param(
        "cw review converge confirm-job delta --ticket-id T-1 -c c "
        f"--job-id {_GATE_JOB_ID} {_CONFIRM_REDIRECTS}",
        id="delta-poll",
    ),
    pytest.param(
        "cw review converge confirm-job full --ticket-id T-1 -c c "
        f"{_CONFIRM_REDIRECTS}",
        id="start",
    ),
]


@pytest.mark.parametrize("command", _CONFIRM_JOB_POLLS)
def test_confirm_job_poll_repeated_past_the_threshold_is_allowed(
    tmp_path: Path, command: str
) -> None:
    worktree = _worktree(tmp_path)

    codes = [_invoke(worktree, command).exit_code for _ in range(5)]

    assert codes == [0] * 5
    assert _blocked_events() == []


_CONFIRM_POLL = (
    "cw review converge confirm-job full --ticket-id T-1 -c c "
    f"--job-id {_GATE_JOB_ID} {_CONFIRM_REDIRECTS}"
)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(f"{_CONFIRM_POLL}; echo x", id="then-echo"),
        pytest.param(f"a && {_CONFIRM_POLL}", id="after-other"),
        pytest.param(f"bash -c '{_CONFIRM_POLL}'", id="bash-c"),
        pytest.param("cw review converge status", id="status"),
    ],
)
def test_confirm_job_chained_or_other_converge_is_not_exempt(
    tmp_path: Path, command: str
) -> None:
    worktree = _worktree(tmp_path)

    codes = [_invoke(worktree, command).exit_code for _ in range(3)]

    assert codes == [0, 0, _BLOCK_EXIT]


def test_unparseable_confirm_job_command_is_not_exempt(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)
    command = 'cw review converge confirm-job full --ticket-id "unterminated'

    codes = [_invoke(worktree, command).exit_code for _ in range(3)]

    assert codes == [0, 0, _BLOCK_EXIT]
