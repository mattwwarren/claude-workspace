"""The ``cw guard-host-kill`` PreToolUse hook handler (#4062).

``pkill`` and ``killall`` match processes by name or pattern across the whole
host, not just this worktree. A headless worker that runs ``pkill -f pytest``
can kill another worktree's test run, and the worker never sees the damage.
The worker should signal the pid of a process it started instead
(:data:`SAFE_FORM`).

The guard is the sixth command on the ``"Bash"`` PreToolUse matcher
:func:`cw.spawn._build_hook_settings` writes into every Claude-hosted worker's
``settings.local.json``, next to :mod:`cw.cli.guard_git_stash` and
:mod:`cw.cli.guard_hook_install`. It is not :mod:`cw.cli.guard_busy_wait`: that
guard has a per-lane kill switch and a different hazard, and turning it off must
not turn this guard off. Codex and opencode runners write no such file and are
not covered; for them the rule is prompt text only.

Scoped to headless workers through
:func:`cw.cli._hook_io.classify_headless_bash`: an operator or interactive
session is never refused. Exits ``2`` with :data:`REFUSAL_REASON` on stderr;
exits ``0`` on everything else. No toggle and no event.

What is refused is the command word of each simple command, found after
skipping keywords, ``NAME=value`` assignments and wrapper commands (``sudo``,
``env``, ``timeout``, ``xargs`` and the rest of :data:`_WRAPPERS`, with their
options and option values). Its basename is then tested: ``killall`` in every
form except the info flags, and ``pkill`` except its info flags and the
parent-scoped ``-P``/``--parent`` forms (in option position, not as another
option's value) without ``--inverse`` or ``-v``. A word that only
*mentions* the name (``which pkill``, ``grep -r pkill src``,
``echo "pkill -f x"``) is not the command word, so it is allowed.

Covered: quoted or backslashed names, ``/usr/bin/pkill``, stacked wrappers,
``;``, ``&&``, ``||``, ``|``, ``&``, newlines, subshells, ``{ }``, ``bash -c``,
``sh -c`` and ``eval`` (two levels), and heredoc bodies fed to a shell.

Known gaps, allowed and documented as residual risk: ``kill $(pgrep ...)``,
``pgrep ... | xargs kill`` and a pid captured from ``pgrep``, ``pidof`` or ``ps``
(dataflow a token guard cannot follow), ``fuser -k``, ``kill -1``, ``pkill -P 1``
or ``-P 0``, backticks and ``$(...)`` inside double quotes, ``$VAR`` as the
command, ``find -exec``, ``env -S``, ``su -c``, ``uv run pkill``, ``flock``,
``watch``, ``parallel``, ``timeout 60 >log pkill x`` (the redirect drops the
duration, so ``pkill`` is read as it), ``true;>log pkill x`` and
``true &&>log pkill x`` (a separator glued to a redirect is not a segment
boundary), ``pkill -P $(cat a.pid) --inverse`` (the unquoted substitution
splits the command, so an inverse flag after it is not seen), ``ssh host
pkill``, ``docker exec``, a third level of nesting, and any script that kills
internally. A command the shared scanner cannot parse at
the top level is allowed (shared with the sibling guards, #4149); a nested
script it cannot parse is skipped and the rest is still checked. The list is not
exhaustive: the guard is best-effort and allows any shell shape or runner it
does not model.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.cli._base import main
from cw.cli._hook_io import (
    _read_hook_stdin_json,
    classify_headless_bash,
    enforce,
)
from cw.cli._lazy import GUARD_HOST_KILL_NAME
from cw.cli._shell_scan import basename, without_redirects

if TYPE_CHECKING:
    from collections.abc import Iterator

# Anchored in the worktree, not $TMPDIR: workers can share a TMPDIR (#4154), so a
# pid file there could name another worker's process.
_PID_DIR: Final = '"$(git rev-parse --show-toplevel)/.cw"'
_PID_FILE: Final = '"$(git rev-parse --show-toplevel)/.cw/<name>.pid"'
SAFE_FORM: Final = (
    "To stop a process you started, signal its own pid: record it in this "
    f"worktree when you start it (`mkdir -p {_PID_DIR}; <command> & echo $! > "
    f'{_PID_FILE}`), then run `kill "$(cat {_PID_FILE})"`; `pkill -P <pid>` '
    "signals that process's children. To bound a command, run it under "
    "`timeout <N>`."
)
REFUSAL_REASON: Final = (
    "BLOCKED (#4062): `pkill` and `killall` match processes by name or pattern "
    "across the whole host, so this command can kill another worktree's test "
    "run. Do not retry this command or another spelling of it, including "
    "`kill $(pgrep ...)` or `pgrep ... | xargs kill`. "
    + SAFE_FORM
    + " If the command only mentions these words in a heredoc, write the file "
    "with the Write tool."
)

_KILLALL: Final = "killall"
_PKILL: Final = "pkill"
_INFO_FLAGS_PKILL: Final = frozenset({"-h", "--help", "-V", "--version"})
_INFO_FLAGS_KILLALL: Final = frozenset({"--help", "-l", "--list", "-V", "--version"})
_END_OF_OPTIONS: Final = "--"
_PARENT_LONG: Final = "--parent"
_PARENT_SHORT: Final = "-P"
_INVERSE_LONG: Final = "--inverse"
# getopt takes any unique prefix; `--i` also starts `--ignore-case`.
_INVERSE_SHORTEST: Final = "--in"
_INVERSE_LETTER: Final = "v"
_KEYWORDS: Final = frozenset(
    {"!", "{", "do", "then", "else", "elif", "if", "while", "until"}
)
_ASSIGNMENT: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_PARENT_DIGIT_OR_DOLLAR: Final = re.compile(r"^-P[0-9$]")
# Every `pkill` option that takes a value: procps-ng, plus `-d` from its man
# page. The macOS value letters (-F -G -P -U -g -t -u) are among them.
_PKILL_VALUE_OPTIONS: Final = frozenset(
    {
        "-F",
        "-G",
        "-O",
        "-P",
        "-U",
        "-d",
        "-g",
        "-p",
        "-q",
        "-r",
        "-s",
        "-t",
        "-u",
        "--cgroup",
        "--delimiter",
        "--env",
        "--euid",
        "--group",
        "--ns",
        "--nslist",
        "--older",
        "--parent",
        "--pgroup",
        "--pid",
        "--pidfile",
        "--queue",
        "--runstates",
        "--session",
        "--signal",
        "--terminal",
        "--uid",
    }
)
# A signal flag is one token even when its name holds a value letter: `-TSTP`
# and `-TRAP` would otherwise read as ending in `-P`.
_SIGNAL_FLAG: Final = re.compile(
    r"^-(?:SIG)?(?:HUP|INT|QUIT|ILL|TRAP|ABRT|IOT|BUS|EMT|FPE|KILL|USR1|SEGV|USR2"
    r"|PIPE|ALRM|TERM|STKFLT|CHLD|CLD|CONT|STOP|TSTP|TTIN|TTOU|URG|XCPU|XFSZ"
    r"|VTALRM|PROF|WINCH|IO|POLL|PWR|SYS|INFO|RT(?:MIN|MAX)(?:[+-][0-9]+)?)$"
)


class _Wrapper(NamedTuple):
    """How a wrapper command consumes its own arguments before the real command.

    ``value_options`` are options that take a separate value, never ones whose
    value is optional or attach-only (``xargs --replace``); ``operands`` are
    positional arguments the wrapper consumes (``timeout``'s duration);
    ``lookup_letters`` are short-option letters, alone or in a cluster, that make
    the wrapper a lookup that runs nothing (``command -v``, ``command -pV``);
    ``lone_dash`` marks a bare ``-`` as an option (``env -`` means ``env -i``)
    rather than the next word.
    """

    value_options: frozenset[str]
    operands: int = 0
    lookup_letters: frozenset[str] = frozenset()
    lone_dash: bool = False


_WRAPPERS: Final[dict[str, _Wrapper]] = {
    "sudo": _Wrapper(
        frozenset(
            {
                "-u",
                "-g",
                "-h",
                "-p",
                "-C",
                "-D",
                "-r",
                "-t",
                "-T",
                "-U",
                "-R",
                "--user",
                "--group",
                "--host",
                "--prompt",
                "--close-from",
                "--chdir",
                "--chroot",
                "--role",
                "--type",
                "--command-timeout",
                "--other-user",
            }
        )
    ),
    "doas": _Wrapper(frozenset({"-u", "-C", "-a"})),
    "env": _Wrapper(
        frozenset({"-u", "-C", "-a", "--unset", "--chdir", "--argv0", "--env0-from"}),
        lone_dash=True,
    ),
    "timeout": _Wrapper(
        frozenset({"-s", "-k", "--signal", "--kill-after"}), operands=1
    ),
    "nice": _Wrapper(frozenset({"-n", "--adjustment"})),
    "ionice": _Wrapper(
        frozenset(
            {
                "-c",
                "-n",
                "-p",
                "-P",
                "-u",
                "--class",
                "--classdata",
                "--pid",
                "--pgid",
                "--uid",
            }
        )
    ),
    "stdbuf": _Wrapper(frozenset({"-i", "-o", "-e", "--input", "--output", "--error"})),
    "xargs": _Wrapper(
        frozenset(
            {
                "-a",
                "-d",
                "-E",
                "-I",
                "-L",
                "-n",
                "-P",
                "-s",
                "--arg-file",
                "--delimiter",
                "--max-args",
                "--max-procs",
                "--max-chars",
                "--process-slot-var",
            }
        )
    ),
    "exec": _Wrapper(frozenset({"-a"})),
    "time": _Wrapper(frozenset({"-o", "-f", "--output", "--format"})),
    "nohup": _Wrapper(frozenset()),
    "setsid": _Wrapper(frozenset()),
    "command": _Wrapper(frozenset(), lookup_letters=frozenset({"v", "V"})),
}


def _option_width(option: str, value_options: frozenset[str]) -> int:
    """How many argv tokens the option *option* occupies (1 or 2).

    A long option is two tokens only when it takes a separate value. In a short
    cluster (``-Eu bob``) the first letter that takes a value decides: two tokens
    when that letter ends the cluster, one when the value is attached (``-uroot``).
    """
    if option.startswith("--"):
        return 2 if option in value_options else 1
    letters = option[1:]
    for position, letter in enumerate(letters):
        if f"-{letter}" in value_options:
            return 2 if position == len(letters) - 1 else 1
    return 1


def _after_wrapper(segment: list[str], index: int, wrapper: _Wrapper) -> int:
    """Index of the first token after *wrapper*'s options and operands.

    Returns ``len(segment)`` for a lookup (``command -v``), which runs nothing.
    """
    position = index
    while position < len(segment):
        arg = segment[position]
        if arg == _END_OF_OPTIONS:
            position += 1
            break
        if not arg.startswith("-") or (arg == "-" and not wrapper.lone_dash):
            break
        if not arg.startswith("--") and wrapper.lookup_letters.intersection(arg[1:]):
            return len(segment)
        position += _option_width(arg, wrapper.value_options)
    return min(position + wrapper.operands, len(segment))


def _command_words(segment: list[str]) -> list[str]:
    """*segment* from its command word on, after keywords, assignments and wrappers.

    Returns ``[]`` when the segment runs nothing (only assignments, a lookup).
    Assignments are tested before the wrapper name, so ``X=/usr/bin/timeout pkill
    y`` reads as an assignment and not as the ``timeout`` wrapper.
    """
    position = 0
    while position < len(segment):
        token = segment[position]
        if token in _KEYWORDS or _ASSIGNMENT.match(token):
            position += 1
            continue
        wrapper = _WRAPPERS.get(basename(token))
        if wrapper is None:
            return segment[position:]
        position = _after_wrapper(segment, position + 1, wrapper)
    return []


def _pkill_option_width(option: str) -> int:
    """How many argv tokens the ``pkill`` option *option* occupies (1 or 2).

    getopt takes any unique prefix of a long option, so ``--sig`` takes a value
    as ``--signal`` does.
    """
    if _SIGNAL_FLAG.match(option):
        return 1
    if option.startswith("--"):
        return 2 if any(n.startswith(option) for n in _PKILL_VALUE_OPTIONS) else 1
    return _option_width(option, _PKILL_VALUE_OPTIONS)


def _pkill_options(args: list[str]) -> Iterator[str]:
    """The *args* ``pkill`` reads as options: before any ``--``, never a value."""
    position = 0
    while position < len(args):
        arg = args[position]
        if arg == _END_OF_OPTIONS:
            return
        if not arg.startswith("-"):
            position += 1
            continue
        yield arg
        position += _pkill_option_width(arg)


def _parent_scoped(args: list[str]) -> bool:
    """Whether *args* carry a ``-P``/``--parent`` scope in option position.

    Only the exact spellings count: ``-HUP`` and ``-PIPE`` are signals, and a
    cluster such as ``-fP 1`` is refused (an accepted false positive). The value
    of another option (``-F -P1``) is not a scope.
    """
    return any(
        option in (_PARENT_SHORT, _PARENT_LONG)
        or option.startswith(f"{_PARENT_LONG}=")
        or _PARENT_DIGIT_OR_DOLLAR.match(option) is not None
        for option in _pkill_options(args)
    )


def _has_inverse_letter(option: str) -> bool:
    """Whether the short option or cluster *option* sets the ``v`` flag.

    Case-sensitive, and the letters after a value option are its value.
    """
    if option.startswith("--") or _SIGNAL_FLAG.match(option):
        return False
    for letter in option[1:]:
        if letter == _INVERSE_LETTER:
            return True
        if f"-{letter}" in _PKILL_VALUE_OPTIONS:
            return False
    return False


def _inverted(args: list[str]) -> bool:
    """Whether *args* carry ``-v``, ``--inverse`` or its abbreviation before ``--``.

    It negates the whole match, parent scope included, so ``pkill -P <pid>
    --inverse`` signals processes outside that parent. ``-v`` does so on macOS.
    """
    for arg in args:
        if arg == _END_OF_OPTIONS:
            break
        if arg.startswith(_INVERSE_SHORTEST) and _INVERSE_LONG.startswith(arg):
            return True
    return any(_has_inverse_letter(option) for option in _pkill_options(args))


def _pkill_refused(args: list[str]) -> bool:
    """Whether ``pkill`` with *args* signals by name or pattern (not info, not -P)."""
    if args and args[0] in _INFO_FLAGS_PKILL:
        return False
    return _inverted(args) or not _parent_scoped(args)


def _killall_refused(args: list[str]) -> bool:
    """Whether ``killall`` with *args* kills by name (not an info flag)."""
    return not (args and args[0] in _INFO_FLAGS_KILLALL)


def _invokes_host_kill(segment: list[str]) -> bool:
    """Whether *segment*'s command word is a refused ``pkill`` or ``killall``."""
    words = _command_words(without_redirects(segment))
    if not words:
        return False
    name = basename(words[0])
    if name == _PKILL:
        return _pkill_refused(words[1:])
    if name == _KILLALL:
        return _killall_refused(words[1:])
    return False


def classify_host_kill(payload: dict[str, object] | None) -> str | None:
    """:data:`REFUSAL_REASON` for a headless worker's host-wide kill, else None.

    Total over the payload's shape; the verdict body is
    :func:`cw.cli._hook_io.classify_headless_bash`.
    """
    return classify_headless_bash(payload, _invokes_host_kill, REFUSAL_REASON)


@main.command(name=GUARD_HOST_KILL_NAME)
def guard_host_kill() -> None:
    """Refuse pkill and killall by name or pattern from a headless worker's Bash call.

    Reads the PreToolUse hook JSON from stdin. Exits 2 on a refusal; exits 0
    (no-op) on everything else, including a fault while reading the worker's
    context file. See :mod:`cw.cli.guard_host_kill`.
    """
    # _read_hook_stdin_json already swallows its own failures. What remains is
    # the context-file read in classify_host_kill: UnicodeDecodeError (a
    # ValueError) from undecodable bytes, ValueError from a NUL in cwd, OSError.
    # enforce stays outside the try so its exit-2 SystemExit is never swallowed.
    try:
        reason = classify_host_kill(_read_hook_stdin_json())
    except (OSError, ValueError, TypeError):
        return
    enforce(reason)
