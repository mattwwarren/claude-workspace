"""Quote-aware shell command scanning shared by the Bash PreToolUse guards.

Extracted from :mod:`cw.cli.guard_hook_install` (#3076) when
``cw guard-git-stash`` (#1418) became the second guard to need the same
tokenising and ``bash -c`` / ``eval`` descent; the same extract-on-second-
consumer move :mod:`cw.cli._hook_io` records. Duplicating it would let the two
guards drift apart.

Best-effort, not adversarial: a command is split into simple commands on shell
separators with :mod:`shlex`, so the words inside a quoted argument (a commit
message, an ``echo``) never form a command, and scripts handed to ``bash -c``
or ``eval`` are followed :data:`MAX_NESTING` levels deep. Scripts that call the
scanned binary internally, and shell constructs ``shlex`` does not model
(backtick substitution), are not seen.

Comments are stripped before tokenising (:func:`_strip_comments`), so a comment
never swallows the newline after it: ``shlex`` consumes the newline that ends a
trailing comment, which would merge the next line into the current simple
command (#3029, #4050). Every consumer therefore gets :func:`line_segments`.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable

_SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
_EVAL: Final = "eval"
_END_OF_OPTIONS: Final = "--"
# A shell also ends its options at a lone ``-``; a lone ``+`` it skips.
_SHELL_END_OF_OPTIONS: Final = frozenset({_END_OF_OPTIONS, "-"})
# Shell option letters that take a value (``-o pipefail``, ``+O extglob``).
_SHELL_VALUE_OPTIONS: Final = ("o", "O")
# Long shell options that take a separate value (bash, then zsh).
_SHELL_VALUE_LONG_OPTIONS: Final = frozenset({"--rcfile", "--init-file", "--emulate"})
# ``bash -c "bash -c '...'"`` is followed this many levels, then given up on.
MAX_NESTING: Final = 2
# Newline is punctuation rather than whitespace so each line is its own segment.
# Comments are removed by :func:`_strip_comments` before this lexer runs, so
# ``#`` is an ordinary character here and never swallows a newline.
_PUNCTUATION: Final = "();<>|&\n"
_SEPARATOR_CHARS: Final = frozenset("();|&\n")
# A ``#`` starts a comment only at the start of a word.
_WORD_START_CHARS: Final = frozenset(" \t\r\n;&|()<>")


def _strip_comments(command: str) -> str:
    """*command* with unquoted ``#`` comments and line continuations removed.

    A ``#`` starts a comment only when it is unquoted, unescaped and at the
    start of a word, so ``$#``, ``${#arr[@]}`` and ``a#b`` survive. A comment is
    dropped up to, but not including, its newline. Outside single quotes a
    backslash escapes one character, and a backslash-newline is a line
    continuation and is removed without changing the word-start state.
    """
    out: list[str] = []
    quote = ""
    word_start = True
    index = 0
    size = len(command)
    while index < size:
        char = command[index]
        if char == "\\" and quote != "'":
            if command[index + 1 : index + 2] == "\n":
                index += 2
                continue
            out.append(command[index : index + 2])
            word_start = False
            index += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
            word_start = False
        elif char == "#" and word_start:
            while index < size and command[index] != "\n":
                index += 1
            continue
        else:
            word_start = char in _WORD_START_CHARS
        out.append(char)
        index += 1
    return "".join(out)


def line_segments(command: str) -> list[list[str]]:
    """*command* as simple commands: token lists split on shell separators.

    Comments are stripped first (see :func:`_strip_comments`) and the tokeniser
    then treats ``#`` as an ordinary character, so every newline stays a
    segment boundary. Raises ``ValueError`` on an unterminated quote or escape.
    """
    lexer = shlex.shlex(
        _strip_comments(command), posix=True, punctuation_chars=_PUNCTUATION
    )
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    lexer.whitespace_split = True
    lexer.commenters = ""
    result: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= _SEPARATOR_CHARS:
            result.append([])
        else:
            result[-1].append(token)
    return [segment for segment in result if segment]


def basename(token: str) -> str:
    """The last path component of *token* (``/usr/bin/git`` -> ``git``)."""
    return token.rsplit("/", 1)[-1]


_REDIRECT_CHARS: Final = frozenset("<>&")


def without_redirects(tokens: list[str]) -> list[str]:
    """*tokens* minus redirections (``> file``, ``2>&1``) and their operands.

    A redirection is not an argument to the command, so ``git stash > /dev/null``
    is still a bare stash. A bare-number token before the operator is its file
    descriptor (``2 >& 1``), not an argument, and is dropped with it.
    """
    kept: list[str] = []
    skip_operand = False
    for token in tokens:
        if skip_operand:
            skip_operand = False
        elif token and set(token) <= _REDIRECT_CHARS:
            skip_operand = True
            if kept and kept[-1].isdigit():
                kept.pop()
        else:
            kept.append(token)
    return kept


def _value_per_letter(cluster: str) -> int:
    """bash: each ``o``/``O`` in a cluster takes one following argument."""
    return sum(cluster.count(letter) for letter in _SHELL_VALUE_OPTIONS)


def _value_after_cluster(cluster: str) -> int:
    """zsh: letters after ``o`` are the option name, so only a final one waits."""
    return int(cluster.endswith(_SHELL_VALUE_OPTIONS))


def _script_after_options(
    args: list[str], values_taken: Callable[[str], int]
) -> str | None:
    """The ``-c`` script in *args*, skipping *values_taken* arguments per cluster."""
    runs_script = False
    index = 0
    while index < len(args) and args[index].startswith(("-", "+")):
        arg = args[index]
        index += 1
        if arg in _SHELL_END_OF_OPTIONS:
            break
        if arg.startswith("--"):
            index += int(arg in _SHELL_VALUE_LONG_OPTIONS)
            continue
        runs_script = runs_script or (arg.startswith("-") and "c" in arg[1:])
        index += values_taken(arg)
    return args[index] if runs_script and index < len(args) else None


def dash_c_scripts(args: list[str]) -> list[str]:
    """The scripts a shell's ``-c`` (alone or in a cluster like ``-lc``) may run.

    The script is the first operand after the options, so an option's value
    (``-o pipefail``) is skipped rather than read as the end of the options.
    Shells disagree on how many values a cluster such as ``-oc`` takes, so both
    readings are returned: a guard must not allow what either one would run.
    """
    found = (
        _script_after_options(args, values_taken)
        for values_taken in (_value_per_letter, _value_after_cluster)
    )
    return list(dict.fromkeys(script for script in found if script is not None))


def _is_parseable(script: str) -> bool:
    """Whether :func:`line_segments` can tokenise *script*."""
    try:
        line_segments(script)
    except ValueError:
        return False
    return True


# Why: a shell or `eval` is looked for at any position, not only the command
# word, so that a shell behind a runner the guard does not know is still
# inspected. The accepted cost: a printed example such as
# `printf '%s' bash -c '...'` is treated as a script.
def nested_scripts(segment: list[str]) -> list[str]:
    """Scripts *segment* hands to ``bash -c`` (or another shell) or ``eval``.

    A candidate that :func:`line_segments` raises ``ValueError`` on is dropped on
    its own, so one unparseable reading never stops a caller from checking the
    other candidates and the later segments.
    """
    scripts: list[str] = []
    for index, token in enumerate(segment):
        name = basename(token)
        if name == _EVAL:
            scripts.append(" ".join(segment[index + 1 :]))
        elif name in _SHELLS:
            # A redirection may sit between `-c` and its script.
            scripts.extend(dash_c_scripts(without_redirects(segment[index + 1 :])))
    return [script for script in scripts if _is_parseable(script)]


def command_matches(
    command: str, segment_predicate: Callable[[list[str]], bool], depth: int = 0
) -> bool:
    """Whether *segment_predicate* holds for a segment of *command* or of a script
    it nests (``bash -c``, ``eval``, up to :data:`MAX_NESTING` levels).

    Raises ``ValueError`` on an unterminated quote or escape in *command*
    itself. :func:`nested_scripts` never returns a script that cannot be parsed.
    """
    for segment in line_segments(command):
        if segment_predicate(segment):
            return True
        if depth < MAX_NESTING and any(
            command_matches(script, segment_predicate, depth + 1)
            for script in nested_scripts(segment)
        ):
            return True
    return False
