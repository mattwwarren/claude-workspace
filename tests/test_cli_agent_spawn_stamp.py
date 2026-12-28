"""Tests for the ``cw agent-spawn-pre`` hook (#1646, split by #1947).

Originally a Pre/Post pair: ``agent-spawn-pre`` increments the "unresolved
subagent spawn" counter in the worktree's ``.claude/cw-context.json`` before
a subagent tool call starts, ``agent-spawn-post`` decremented it when that
call returned. #1947 removed the Post half — replaying a live async
``Agent(isolation="worktree")`` spawn showed ``PostToolUse:Agent`` fires at
launch-return (the ``Async agent launched successfully.`` tool_result), not
subagent completion, so the pair balanced back to 0 while the harness's own
turn accounting still reported the background agent pending. ``cw
signal-stop`` (``cli/stop_hook/``, tested in ``tests/test_cli_stop_hook.py``)
now owns clearing/snapshotting the counter instead, driven off the hook
payload's own ``background_tasks`` list.

``agent-spawn-pre`` fails open: unreadable stdin, a missing/malformed context,
or a contended lock all yield a silent exit 0. Its one refusal is a spawn that
sets ``name`` in a headless worker (#2688).

Hook payload fixtures in this file are redacted copies of a **real** captured
``PreToolUse`` payload (captured 2026-08-12 against Claude Code via a
temporary catch-all hook in a live dispatch worktree), not hand-authored
from prose. That capture is also what settled the matcher name: the subagent
tool reports ``"tool_name": "Agent"``, not ``"Task"``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw._hook_context import _LOCK_TIMEOUT_SECS_DEFAULT, _context_lock
from cw.cli import main
from cw.cli.agent_spawn_stamp import _last_stamped_at, _unresolved_count
from cw.models import (
    AGENT_SPAWN_STAMP_KEY,
    AGENT_SPAWN_UNRESOLVED_COUNT_KEY,
    HOOK_CONTEXT_RELATIVE_PATH,
)
from tests._shared.stop_hook_context import (
    _headless_worktree,
    _hold_context_lock,
    _invoke_hook_command,
    _read_stamp,
    _write_global_toggle,
    _write_hook_context_file,
)

if TYPE_CHECKING:
    from pathlib import Path

# Redacted capture of a real PreToolUse payload for a subagent spawn. Only the
# ``cwd`` is substituted per-test; every other key (including the ones the
# handler ignores) is preserved from the capture so the fixture keeps the
# shape production actually delivers.
_PRE_PAYLOAD: dict[str, object] = {
    "session_id": "00000000-0000-0000-0000-000000000000",
    "transcript_path": "/home/redacted/.claude/projects/-redacted/redacted.jsonl",
    "cwd": "/redacted",
    "prompt_id": "00000000-0000-0000-0000-000000000001",
    "permission_mode": "auto",
    "agent_id": "0000000000000000a",
    "agent_type": "general-purpose",
    "effort": {"level": "high"},
    "hook_event_name": "PreToolUse",
    "tool_name": "Agent",
    "tool_input": {
        "description": "Trivial matcher probe",
        "prompt": "redacted",
        "subagent_type": "Explore",
        "model": "haiku",
        "run_in_background": False,
    },
    "tool_use_id": "toolu_0000000000000000000000",
}


def _payload(base: dict[str, object], cwd: Path) -> dict[str, object]:
    """Return *base* with ``cwd`` pointed at the test worktree."""
    return {**base, "cwd": str(cwd)}


def _read_count(worktree: Path) -> int:
    """Return the on-disk unresolved-spawn count for *worktree*."""
    context = json.loads(
        (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    stamp = context[AGENT_SPAWN_STAMP_KEY]
    count = stamp[AGENT_SPAWN_UNRESOLVED_COUNT_KEY]
    assert isinstance(count, int)
    return count


def _stamped_worktree(tmp_path: Path, name: str = "wt") -> Path:
    """Create a worktree carrying a freshly-written cw-context.json."""
    worktree = tmp_path / name
    worktree.mkdir()
    _write_hook_context_file(worktree)
    return worktree


def test_pretooluse_sets_unresolved_marker(tmp_path: Path) -> None:
    """agent-spawn-pre increments the unresolved-spawn counter to 1."""
    worktree = _stamped_worktree(tmp_path)
    assert _read_count(worktree) == 0

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 1


def test_pretooluse_stamps_last_stamped_at(tmp_path: Path) -> None:
    """agent-spawn-pre records when the unresolved spawn began."""
    worktree = _stamped_worktree(tmp_path)

    _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    context = json.loads(
        (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert context[AGENT_SPAWN_STAMP_KEY]["last_stamped_at"] is not None


def test_pre_hook_accumulates_across_parallel_spawns(tmp_path: Path) -> None:
    """Two Pre calls before any clear reach 2 — a boolean marker would lose one.

    Claude Code can dispatch several subagent ``tool_use`` blocks in a single
    assistant turn, so two Pre hooks can fire before the next Stop clears the
    counter. The counter shape (rather than a flag) is what keeps the second
    spawn's Pre from being swallowed by the first.

    Invoked sequentially rather than from threads on purpose: ``CliRunner``
    swaps ``sys.stdin`` process-wide, so concurrent in-process invocations
    would race on the harness, not on the code under test. The lock itself is
    covered by ``test_pre_hook_fails_open_on_lock_exhaustion``.
    """
    worktree = _stamped_worktree(tmp_path)

    _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))
    _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert _read_count(worktree) == 2


def test_pre_hook_never_crashes_on_malformed_stdin() -> None:
    """Non-JSON stdin → silent exit 0 (a hook must never crash)."""
    from click.testing import CliRunner

    result = CliRunner().invoke(main, ["agent-spawn-pre"], input="not json at all")

    assert result.exit_code == 0


def test_pre_hook_never_crashes_on_malformed_context(tmp_path: Path) -> None:
    """A corrupt cw-context.json is left untouched, exit 0."""
    worktree = tmp_path / "broken"
    (worktree / ".claude").mkdir(parents=True)
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context_path.write_text("{ not json", encoding="utf-8")

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert context_path.read_text(encoding="utf-8") == "{ not json"


def test_pre_hook_never_crashes_on_missing_cwd(tmp_path: Path) -> None:
    """A payload with no ``cwd`` key → silent exit 0."""
    payload = {k: v for k, v in _PRE_PAYLOAD.items() if k != "cwd"}

    result = _invoke_hook_command("agent-spawn-pre", payload)

    assert result.exit_code == 0


def test_pre_hook_never_crashes_on_missing_context_file(tmp_path: Path) -> None:
    """No cw-context.json at all under cwd → silent exit 0, nothing created.

    Distinct from ``test_pre_hook_never_crashes_on_malformed_context`` (a
    *present* but corrupt file): this exercises
    ``_hook_context._write_cw_context_locked``'s ``not context_path.is_file()``
    guard, reachable from a bare/legacy worktree that never got
    ``spawn._write_hook_context`` seeded.
    """
    bare = tmp_path / "bare"
    bare.mkdir()

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, bare))

    assert result.exit_code == 0
    assert not (bare / HOOK_CONTEXT_RELATIVE_PATH).exists()


def test_pre_hook_write_cw_context_locked_fails_open_on_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected error inside the locked write itself is swallowed.

    Distinct from ``test_pre_hook_survives_unexpected_error`` (which patches
    ``_adjust_unresolved_count`` wholesale, proving only the command-level
    try/except): this patches ``atomic_write_text`` so the failure originates
    *inside* ``_hook_context._write_cw_context_locked``'s own try/except, proving
    that inner guard is what fails open -- the counter must not advance.
    """

    def _boom(_path: object, _text: str) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr("cw._hook_context.atomic_write_text", _boom)
    worktree = _stamped_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 0


def test_pre_hook_survives_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash inside the stamp body is swallowed → exit 0 (hook never wedges)."""

    def _boom(_delta: int, _payload: dict[str, object] | None) -> None:
        msg = "unexpected"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.cli.agent_spawn_stamp._adjust_unresolved_count", _boom)

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, tmp_path))

    assert result.exit_code == 0


def test_pre_hook_fails_open_on_lock_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held per-worktree lock → bounded retry exhausts, exit 0, no stamp.

    The blast radius this guards: ``PreToolUse`` runs synchronously in the
    live worker's own turn, so a plain blocking ``LOCK_EX`` would hang the
    worker itself on contention. Exhaustion must fail open (skip the stamp),
    never block.

    Patches ``cw._hook_context._LOCK_TIMEOUT_SECS_DEFAULT`` (#1947 shared
    the lock primitive with ``cw signal-stop``; #2458 moved it below
    ``cw.cli``) — ``_context_lock`` reads the module-global where it is
    *defined*, so patching a copy imported elsewhere would silently be a
    no-op.
    """
    monkeypatch.setattr(
        "cw._hook_context._LOCK_TIMEOUT_SECS_DEFAULT", 0.05, raising=True
    )
    worktree = _stamped_worktree(tmp_path)

    with _hold_context_lock(worktree):
        result = _invoke_hook_command(
            "agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree)
        )

    assert result.exit_code == 0
    assert _read_count(worktree) == 0


def test_context_lock_yields_true_when_uncontended(tmp_path: Path) -> None:
    """The lock helper reports acquisition on an uncontended worktree."""
    worktree = _stamped_worktree(tmp_path)

    with _context_lock(worktree / HOOK_CONTEXT_RELATIVE_PATH) as acquired:
        assert acquired is True


def test_unresolved_count_reads_legacy_context_as_zero(tmp_path: Path) -> None:
    """A pre-v5 context with no stamp key reads as 0, not an error."""
    assert _unresolved_count({}) == 0
    assert _unresolved_count({AGENT_SPAWN_STAMP_KEY: "not-a-dict"}) == 0
    assert _unresolved_count({AGENT_SPAWN_STAMP_KEY: {}}) == 0
    assert (
        _unresolved_count(
            {AGENT_SPAWN_STAMP_KEY: {AGENT_SPAWN_UNRESOLVED_COUNT_KEY: True}}
        )
        == 0
    )
    assert (
        _unresolved_count(
            {AGENT_SPAWN_STAMP_KEY: {AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 3}}
        )
        == 3
    )


def test_last_stamped_at_tolerates_every_odd_shape() -> None:
    """The timestamp reader degrades to None rather than propagating junk.

    It feeds the decrement path's carry-forward, so a non-str value here would
    otherwise be written straight back into the context on the next write.
    """
    assert _last_stamped_at({}) is None
    assert _last_stamped_at({AGENT_SPAWN_STAMP_KEY: "not-a-dict"}) is None
    assert _last_stamped_at({AGENT_SPAWN_STAMP_KEY: {}}) is None
    assert _last_stamped_at({AGENT_SPAWN_STAMP_KEY: {"last_stamped_at": 7}}) is None
    assert (
        _last_stamped_at({AGENT_SPAWN_STAMP_KEY: {"last_stamped_at": "2026-01-01"}})
        == "2026-01-01"
    )


def test_lock_timeout_default_is_bounded() -> None:
    """The retry budget is small — this runs inside the worker's own turn."""
    assert 0 < _LOCK_TIMEOUT_SECS_DEFAULT <= 1.0


def _pre_tool_input() -> dict[str, object]:
    """Return a mutable copy of ``_PRE_PAYLOAD["tool_input"]``, narrowed.

    The capture is annotated ``dict[str, object]`` so that it can hold the
    payload's mixed value types, which makes indexing it yield ``object`` —
    and every builder that wants to add or drop a ``tool_input`` key a type
    error. Narrowing once, here, is what keeps the three builders free of
    inline suppressions; the ``isinstance`` check also means a future edit
    that reshapes the fixture fails loudly rather than at the use site.

    Returns a copy so a builder cannot mutate the shared capture, which would
    leak between tests in fixture-order-dependent ways.
    """
    tool_input = _PRE_PAYLOAD["tool_input"]
    assert isinstance(tool_input, dict)
    return dict(tool_input)


def _fork_payload(cwd: Path) -> dict[str, object]:
    """The real capture with ``subagent_type`` set to ``fork``."""
    tool_input = {**_pre_tool_input(), "subagent_type": "fork"}
    return {**_PRE_PAYLOAD, "cwd": str(cwd), "tool_input": tool_input}


def _named_payload(
    cwd: Path, subagent_type: str = "general-purpose", name: str = "impl-2688"
) -> dict[str, object]:
    """The real capture plus a top-level ``name`` (#2688): a teammate spawn.

    Redacted rendering of the observed transcript shape
    ``"subagent_type":"general-purpose","name":"impl-44"``.
    """
    tool_input = {**_pre_tool_input(), "subagent_type": subagent_type, "name": name}
    return {**_PRE_PAYLOAD, "cwd": str(cwd), "tool_input": tool_input}


def _untyped_payload(cwd: Path) -> dict[str, object]:
    """The real capture with the ``subagent_type`` key removed entirely."""
    tool_input = {k: v for k, v in _pre_tool_input().items() if k != "subagent_type"}
    return {**_PRE_PAYLOAD, "cwd": str(cwd), "tool_input": tool_input}


def test_pre_hook_stamps_an_explicit_fork_spawn(tmp_path: Path) -> None:
    """#4596: a fork is no longer refused, so the spawn is counted."""
    worktree = _headless_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _fork_payload(worktree))

    assert result.exit_code == 0
    assert result.output == ""
    assert _read_count(worktree) == 1


def test_pre_hook_still_stamps_a_named_subagent_type(tmp_path: Path) -> None:
    """The real capture (``subagent_type: "Explore"``) is stamped."""
    worktree = _headless_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 1


def test_pre_hook_stamps_an_omitted_subagent_type(tmp_path: Path) -> None:
    """#4596: an untyped spawn is no longer refused, so it is counted."""
    worktree = _headless_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _untyped_payload(worktree))

    assert result.exit_code == 0
    assert result.output == ""
    assert _read_count(worktree) == 1


@pytest.mark.parametrize("key", ["busy_wait_guard_enabled", "not_a_setting"])
def test_pre_hook_stamps_an_allowed_spawn_when_the_config_does_not_load(
    tmp_path: Path, tmp_config_dir: Path, key: str
) -> None:
    """The toggle is read only for a spawn that would be refused.

    A config error fails open, and it must not take the counter with it.
    """
    _write_global_toggle(tmp_config_dir, key, "true")
    worktree = _headless_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 1


def test_pre_hook_allows_a_fork_in_a_non_headless_worker(tmp_path: Path) -> None:
    """An operator's own interactive session keeps its fork, and its stamp."""
    worktree = tmp_path / "interactive"
    worktree.mkdir()
    _write_hook_context_file(worktree, headless=False)

    result = _invoke_hook_command("agent-spawn-pre", _fork_payload(worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 1


def test_pre_hook_reads_stdin_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The classifier and the stamp share ONE stdin read (#2211 MUST_FIX).

    stdin is consumable exactly once per process. A second
    ``sys.stdin.read()`` on this path would return an empty string in
    production — the stamp would silently stop finding its ``cwd`` — so the
    regression is invisible to an exit-code assertion alone. This stub makes
    the second read loud instead: it raises, and the surrounding fail-open
    ``except Exception`` would turn the refusal into a silent exit 0.
    """
    worktree = _headless_worktree(tmp_path)
    reads: list[int] = []

    class _OnceStdin:
        def read(self) -> str:
            reads.append(1)
            if len(reads) > 1:
                msg = "stdin read twice"
                raise OSError(msg)
            return json.dumps(_named_payload(worktree))

    monkeypatch.setattr("sys.stdin", _OnceStdin())

    with pytest.raises(SystemExit) as excinfo:
        main.main(["agent-spawn-pre"], standalone_mode=False)

    assert excinfo.value.code == 2
    assert reads == [1]


def test_pre_hook_refuses_a_named_spawn(tmp_path: Path) -> None:
    """#2688: a named spawn is an addressable teammate — exit 2, no stamp.

    The spawn never happens, so the counter must not advance: left at 1 it
    would make the worker look like it died mid-spawn.
    """
    worktree = _headless_worktree(tmp_path)

    result = _invoke_hook_command("agent-spawn-pre", _named_payload(worktree))

    assert result.exit_code == 2
    assert "#2688" in result.output
    assert _read_count(worktree) == 0


def test_pre_hook_allows_a_named_spawn_in_a_non_headless_worker(
    tmp_path: Path,
) -> None:
    """An operator's interactive session keeps its named spawn, and its stamp."""
    worktree = tmp_path / "interactive"
    worktree.mkdir()
    _write_hook_context_file(worktree, headless=False)

    result = _invoke_hook_command("agent-spawn-pre", _named_payload(worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 1


def test_pre_hook_increment_drops_stale_entries(tmp_path: Path) -> None:
    """A spawn increment rewrites the stamp wholesale (#2688 non-goal, pinned).

    The Stop hook's diagnostic ``entries`` summary described the previous
    Stop's ``background_tasks``; the new spawn has made it stale, so dropping
    it until the next Stop re-snapshots is acceptable — and is what happens.
    """
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(
        worktree,
        headless=True,
        stamp={
            AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 1,
            "last_stamped_at": "2026-10-15T00:00:00+00:00",
            "entries": [
                {
                    "entry_type": "dict",
                    "keys": ["id"],
                    "types": {"id": "str"},
                    "values": {"id": "t1"},
                }
            ],
        },
    )

    result = _invoke_hook_command("agent-spawn-pre", _payload(_PRE_PAYLOAD, worktree))

    assert result.exit_code == 0
    assert _read_count(worktree) == 2
    assert "entries" not in _read_stamp(worktree)
