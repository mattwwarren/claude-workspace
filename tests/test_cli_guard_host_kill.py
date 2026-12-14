"""Tests for the ``cw guard-host-kill`` PreToolUse hook command (#4062).

``pkill`` and ``killall`` match processes across the whole host. In a headless
dispatch worker the guard refuses them (exit 2) unless the call only asks for
help or scopes ``pkill`` to a parent (``-P``). Every other outcome is a no-op
(exit 0, empty stderr): a name that appears only as an argument, a
``kill``/``pgrep`` call, an operator or interactive session, a payload the guard
cannot read, or a fault while reading the worker's context file.

Pinned gaps (``kill $(pgrep ...)``, ``fuser -k``, backticks, ``ssh host pkill``)
are allowed on purpose and documented in the module; they are listed in
``_PINNED_GAPS`` so a future detector flips them deliberately.

These tests classify command strings; only the advised-form test runs one.
"""

from __future__ import annotations

import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.cli._lazy import GUARD_HOST_KILL_NAME
from cw.cli._shell_scan import line_segments
from cw.cli.guard_host_kill import (
    _WRAPPERS,
    REFUSAL_REASON,
    SAFE_FORM,
    classify_host_kill,
)
from tests._shared.git_repos import _clean_git_env
from tests._shared.stop_hook_context import (
    _headless_worktree,
    _invoke_hook_command,
    _write_hook_context_file,
)
from tests.test_cli_guard_hook_install import _payload

_BLOCK_EXIT = 2
_COMMAND = GUARD_HOST_KILL_NAME

_REFUSED = [
    # Basic forms.
    "pkill -f pytest",
    'pkill -f "pytest tests/ -m not integration"',
    "pkill",
    "pkill -9 -f x",
    "pkill -HUP -f x",
    "pkill -PIPE x",
    "pkill -fP 1",
    "pkill -l x",
    "pkill -f x -- -P 5",
    "killall x",
    "killall",
    "killall -9 node",
    "killall -u me python",
    "killall -0 x",
    # A parent flag that is another option's value scopes nothing.
    "pkill -F -P1 x",
    "pkill --signal -P1 x",
    "pkill --cgroup --parent=1 x",
    "pkill --sig -P1 x",
    # --inverse negates the parent scope too, on either side of it.
    "pkill -P 1234 --inverse x",
    "pkill --inverse -P 1234 x",
    "pkill --parent=1234 --inv x",
    "pkill --in --parent 1234 x",
    # So does `-v`, which macOS reads as inverse.
    "pkill -v -P 1 x",
    "pkill -fv -P 1 x",
    "pkill -P 1 -v x",
    # Spelling.
    "/usr/bin/pkill x",
    "\\pkill x",
    "'pkill' -f x",
    "FOO=1 pkill x",
    "X=/usr/bin/timeout pkill y",
    # Wrappers.
    "sudo pkill x",
    "sudo -u bob killall x",
    "sudo -Eu bob pkill x",
    "sudo -uroot pkill x",
    "doas pkill x",
    "env -i FOO=1 pkill x",
    "env - pkill -f pytest",
    "env - FOO=1 pkill x",
    "timeout 60 pkill x",
    "timeout -k 5 60 pkill x",
    "timeout -s KILL 10s killall x",
    "xargs pkill -f",
    "echo x | xargs -r killall",
    "xargs -I {} pkill -f {}",
    "nohup pkill x",
    "setsid killall x",
    "nice -n 5 pkill x",
    "ionice -c 3 pkill x",
    "stdbuf -oL pkill x",
    "command pkill x",
    "command -p pkill x",
    "exec killall x",
    "time -p pkill x",
    "sudo timeout 5 pkill x",
    "sudo -- pkill x",
    # Wrapper options taking a separate value.
    "xargs --max-chars 100 pkill x",
    "xargs --process-slot-var V pkill x",
    "env -a n pkill x",
    "env --argv0 n pkill x",
    "env --env0-from f pkill x",
    "sudo -R /r pkill x",
    "sudo --chroot /r pkill x",
    "sudo --chdir /d pkill x",
    "sudo --close-from 3 pkill x",
    "sudo --host h pkill x",
    "sudo --prompt p pkill x",
    "sudo --role r pkill x",
    "sudo --type t pkill x",
    "sudo --command-timeout 5 pkill x",
    "sudo --other-user bob pkill x",
    "ionice -p 1 pkill x",
    "ionice -P 1 pkill x",
    "ionice -u 1 pkill x",
    "ionice --pid 1 pkill x",
    "ionice --pgid 1 pkill x",
    "ionice --uid 1 pkill x",
    "xargs --max-lines pkill x",
    "xargs --replace pkill x",
    "xargs --eof pkill x",
    # Shell option clusters taking a value, and attached option names.
    "bash -oc pipefail 'pkill x'",
    "bash -eoc pipefail 'pkill x'",
    "bash -eox pipefail -c 'pkill x'",
    "zsh -oerrexit -c 'pkill x'",
    "zsh -coerrexit 'pkill x' arg0",
    # Long shell options taking a separate value.
    "bash --rcfile /dev/null -c 'pkill x'",
    "bash --init-file /dev/null -c 'pkill x'",
    "zsh --emulate sh -c 'pkill x'",
    # `ksh` is not a scanned shell, so only the --emulate skip finds this one.
    "zsh --emulate ksh -c 'pkill x'",
    # `--` ends the options, so the next argument is the script.
    "bash -c -- 'pkill x'",
    "bash -c -- '-x; pkill x'",
    "bash -c -- '+x; pkill x'",
    # A lone `-` ends them too.
    "bash -c - '-x; pkill x'",
    # Structure.
    "a; pkill x",
    "a || pkill x",
    "a & pkill x",
    "(pkill x)",
    "v=$(pkill x)",
    "{ pkill x; }",
    "! pkill x",
    "if pkill x; then :; fi",
    "while pkill x; do :; done",
    "until pkill x; do :; done",
    "if true; then pkill x; fi",
    "if true; then :; else pkill x; fi",
    "if false; then :; elif pkill x; then :; fi",
    "for i in 1; do pkill x; done",
    "true && pkill x",
    ">log pkill x",
    # The 60 is timeout's duration, not an fd for the redirection after it.
    "timeout 60 >log pkill x",
    "2>/dev/null pkill x",
    # Nesting.
    "bash -c 'pkill x'",
    "bash -lc 'killall x'",
    "sudo bash -c 'pkill x'",
    "eval pkill x",
    "bash -c \"bash -c 'pkill x'\"",
    "bash -o pipefail -c 'pkill x'",
    "bash -euo pipefail -c 'pkill x'",
    # A redirection around a shell's -c script is not the script.
    "bash -c >/dev/null 'pkill x'",
    "bash >/dev/null -c 'pkill x'",
    "bash -c 2>/dev/null 'pkill x'",
    # Comments, continuations, heredocs.
    "echo hi # n\npkill x",
    "pkill x # n\necho y",
    "pkill \\\n-f x",
    "bash <<EOF\npkill x\nEOF",
    "cat > f <<EOF\npkill -f x\nEOF",
    # An unparseable nested candidate does not stop the rest of the scan.
    "printf '%s' bash -o pipefail -c \"O'Reilly\"; pkill x",
    "zsh -coerrexit 'pkill x' \"O'Reilly\"",
]

_ALLOWED = [
    # After `--` the script is `-x`; the later argument is only `$0`.
    "bash -c -- -x 'pkill x'",
    "bash -c - -x 'pkill x'",
    # Parent-scoped pkill.
    "pkill -P $$",
    "pkill -P $! -f server",
    "pkill -P 1234",
    "pkill -P1234",
    'pkill -P "$pid"',
    "pkill --parent 1234",
    "pkill --parent=1234",
    "pkill -TERM -P 1234",
    # Signal names that end in P are not `-P` waiting for a value.
    "pkill -TSTP -P 1234",
    "pkill -TRAP -P 1234",
    "pkill -F s.pid -P 1234",
    # A `v` that is another option's value, or part of a signal name.
    "pkill -P 1234 -uvera x",
    "pkill -SEGV -P 1234",
    "pkill -P $(cat s.pid)",
    "pkill -P 1234 >/dev/null 2>&1",
    # After `--` it is a pattern, and other --i options do not invert.
    "pkill -P 1234 -- --inverse",
    "pkill -P 1234 --ignore-case x",
    # Info flags.
    "pkill --help",
    "pkill -V",
    "killall --help",
    "killall -l",
    "killall --list",
    # Own pid and read-only.
    "kill 1234",
    'kill "$pid"',
    "kill %1",
    "pgrep -f x",
    "pidof x",
    # Mentions only.
    "which pkill",
    "command -v killall",
    "command -pv pkill",
    "command -pV killall",
    "man pkill",
    "echo pkill",
    "grep -rn pkill src/",
    "rg 'pkill|killall' .",
    "timeout 60 grep -r pkill src",
    "xargs grep killall",
    'echo "pkill -f x"',
    'git commit -m "never pkill -f"',
    'gh issue comment --body "killall x"',
    "echo hi # pkill x",
]

# Allowed on purpose: out of the token guard's reach. Documented as residual
# risk in the module docstring and CONFIG_REFERENCE; the prompt forbids them.
_PINNED_GAPS = [
    "kill $(pgrep -f x)",
    "pgrep -f x | xargs kill",
    "fuser -k 8000/tcp",
    "echo `pkill x`",
    'echo "$(pkill x)"',
    "find . -exec pkill y \\;",
    "ssh h pkill x",
    "docker exec c pkill x",
    "uv run pkill x",
    "flock /tmp/lock pkill x",
    "watch pkill x",
    "parallel pkill ::: x",
    "true;>log pkill x",
    "true &&>log pkill x",
    "pkill -P $(cat a.pid) --inverse",
    "$K -f x",
    'bash -c "bash -c \\"bash -c \'pkill x\'\\""',
]

# Typed out rather than imported, so drift in the module constant is caught.
_ADVISED_START = (
    'mkdir -p "$(git rev-parse --show-toplevel)/.cw"; <command> & '
    'echo $! > "$(git rev-parse --show-toplevel)/.cw/<name>.pid"'
)
_ADVISED_KILL = 'kill "$(cat "$(git rev-parse --show-toplevel)/.cw/<name>.pid")"'
_SAFE_FORM_SENTENCE = (
    "To stop a process you started, signal its own pid: record it in this "
    f"worktree when you start it (`{_ADVISED_START}`), then run "
    f"`{_ADVISED_KILL}`; `pkill -P <pid>` signals that process's children. "
    "To bound a command, run it under `timeout <N>`."
)


def _invoke(cwd: object, command: object, **kwargs: Any) -> Any:
    return _invoke_hook_command(_COMMAND, _payload(cwd, command, **kwargs))


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", _REFUSED)
def test_refuses_host_wide_kill_in_headless_worker(
    tmp_path: Path, command: str
) -> None:
    result = _invoke(_headless_worktree(tmp_path), command)

    assert result.exit_code == _BLOCK_EXIT
    assert result.stderr == REFUSAL_REASON + "\n"


@pytest.mark.parametrize("wrapper", sorted(_WRAPPERS))
def test_every_wrapper_with_a_value_option_is_walked(
    tmp_path: Path, wrapper: str
) -> None:
    """Each value option consumes its value, so the real command is still found."""
    cwd = _headless_worktree(tmp_path)
    for option in sorted(_WRAPPERS[wrapper].value_options):
        operand = " 5" if _WRAPPERS[wrapper].operands else ""
        command = f"{wrapper} {option} v{operand} pkill x"
        assert classify_host_kill(_payload(cwd, command)) == REFUSAL_REASON, command


def test_refusal_text_names_the_safe_alternative(tmp_path: Path) -> None:
    result = _invoke(_headless_worktree(tmp_path), "pkill -f x")

    assert result.stderr == REFUSAL_REASON + "\n"
    assert REFUSAL_REASON.startswith("BLOCKED (#4062): ")
    assert "Do not retry this command or another spelling of it" in REFUSAL_REASON
    assert "kill $(pgrep" in REFUSAL_REASON
    assert "pgrep ... | xargs kill" in REFUSAL_REASON
    assert SAFE_FORM in REFUSAL_REASON
    assert SAFE_FORM == _SAFE_FORM_SENTENCE
    assert "Write tool" in REFUSAL_REASON


@pytest.mark.parametrize("command", [_ADVISED_START, _ADVISED_KILL])
def test_the_advised_form_is_allowed(tmp_path: Path, command: str) -> None:
    # line_segments first: an unparseable command would be allowed by fail-open.
    assert line_segments(command)

    result = _invoke(_headless_worktree(tmp_path), command)

    assert result.exit_code == 0
    assert result.stderr == ""


@pytest.mark.platform_sensitive
def test_the_advised_form_runs_before_the_pid_directory_exists(
    make_git_repo: Callable[..., Path],
) -> None:
    """The advised commands, run in bash from a subdirectory of a fresh worktree.

    The only process signalled is the ``sleep`` the script itself started.
    """
    repo = make_git_repo("advised-form")
    subdir = repo / "sub"
    subdir.mkdir()
    start = _ADVISED_START.replace("<command>", "sleep 30 >/dev/null 2>&1")
    script = "\n".join([start, _ADVISED_KILL, 'wait "$!"; echo $?'])

    done = subprocess.run(
        ["bash", "-c", script.replace("<name>", "server")],
        cwd=subdir,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    # macOS ships bash 3.2, which reports the signalled job on stderr.
    assert [ln for ln in done.stderr.splitlines() if "Terminated" not in ln] == []
    assert done.stdout.strip() == str(128 + signal.SIGTERM)
    assert (repo / ".cw" / "server.pid").is_file()


# ---------------------------------------------------------------------------
# Allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", _ALLOWED + _PINNED_GAPS)
def test_allows_scoped_info_read_only_and_pinned_gaps(
    tmp_path: Path, command: str
) -> None:
    result = _invoke(_headless_worktree(tmp_path), command)

    assert result.exit_code == 0
    assert result.stderr == ""


def test_allows_in_non_headless_context(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree)

    result = _invoke(worktree, "pkill -f pytest")

    assert result.exit_code == 0
    assert result.stderr == ""


def test_allows_when_cwd_has_no_context(ancestor_free_dir: Path) -> None:
    result = _invoke(ancestor_free_dir / "bare", "pkill -f pytest")
    assert result.exit_code == 0
    assert result.stderr == ""


def test_allows_a_non_bash_tool(tmp_path: Path) -> None:
    result = _invoke_hook_command(
        _COMMAND,
        _payload(_headless_worktree(tmp_path), "pkill x", tool_name="Read"),
    )
    assert result.exit_code == 0
    assert result.stderr == ""


@pytest.mark.parametrize("command", [None, 7, ["pkill", "x"]])
def test_allows_a_non_string_command(tmp_path: Path, command: object) -> None:
    result = _invoke(_headless_worktree(tmp_path), command)
    assert result.exit_code == 0
    assert result.stderr == ""


def test_allows_a_missing_command(tmp_path: Path) -> None:
    payload = _payload(_headless_worktree(tmp_path), "pkill x")
    payload["tool_input"] = {"run_in_background": False}
    result = _invoke_hook_command(_COMMAND, payload)
    assert result.exit_code == 0
    assert result.stderr == ""


# ---------------------------------------------------------------------------
# Fail-open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stdin", ["", "not json", "[1, 2]"])
def test_malformed_or_empty_stdin_is_a_no_op(stdin: str) -> None:
    result = CliRunner().invoke(main, [_COMMAND], input=stdin)

    assert result.exit_code == 0
    assert result.stderr == ""


@pytest.mark.parametrize("exc_type", [OSError, ValueError, TypeError])
def test_classifier_fault_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    def _raise(_payload: object) -> str | None:
        raise exc_type

    monkeypatch.setattr("cw.cli.guard_host_kill.classify_host_kill", _raise)

    result = _invoke(_headless_worktree(tmp_path), "pkill -f x")

    assert result.exit_code == 0
    assert result.stderr == ""


def test_undecodable_context_file_fails_open(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    (worktree / ".claude").mkdir(parents=True)
    (worktree / ".claude" / "cw-context.json").write_bytes(b"\xff\xfe\x00bad")

    result = _invoke(worktree, "pkill -f x")

    assert result.exit_code == 0
    assert result.stderr == ""


def test_nul_in_cwd_fails_open() -> None:
    result = _invoke("/tmp/has\x00nul", "pkill -f x")

    assert result.exit_code == 0
    assert result.stderr == ""


def test_classifier_refuses_in_headless_worker(tmp_path: Path) -> None:
    payload = _payload(_headless_worktree(tmp_path), "killall node")
    assert classify_host_kill(payload) == REFUSAL_REASON


def test_classifier_allows_scoped_pkill_in_headless_worker(tmp_path: Path) -> None:
    payload = _payload(_headless_worktree(tmp_path), "pkill -P 1234 -f x")
    assert classify_host_kill(payload) is None


def test_classifier_none_payload() -> None:
    assert classify_host_kill(None) is None


def test_classifier_unterminated_quote_gives_no_verdict(tmp_path: Path) -> None:
    payload = _payload(_headless_worktree(tmp_path), "pkill 'unterminated")
    assert classify_host_kill(payload) is None
