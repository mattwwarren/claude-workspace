"""The ``operators_only`` checks of :mod:`cw.cli._shell_scan` (#4151).

``cw queue peek`` must take only a command that certainly runs for a PR create,
so its mode refuses a token stream that :mod:`shlex` would split into commands
bash does not run. The guards never call these checks. The shell vocabulary the
checks share with the scanner lives here too, so that this module imports
nothing from the scanner.
"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import Final

# Newline is punctuation rather than whitespace so each line is its own segment.
PUNCTUATION: Final = "();<>|&\n"
PUNCTUATION_CHARS: Final = frozenset(PUNCTUATION)
BACKTICK: Final = "`"
_SEPARATOR_CHARS: Final = frozenset("();|&\n")
# A redirection operator, with the separator glued to it, if any (``)>``).
_REDIRECTION_RE: Final = re.compile(
    r"(?P<separator>[();|&\n]*?)(?:&>>?|<<<|<<|<>|<&|>&|>>|>\||[<>])"
)
_FUNCTION_KEYWORD: Final = "function"
# Words after which the next word is still in command position.
OPENING_KEYWORDS: Final = frozenset(
    {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
)
# The words after which ``function`` is still a keyword.
_BEFORE_COMMAND: Final = OPENING_KEYWORDS | {"time", "-p", "--", "coproc"}


def is_separator(token: str) -> bool:
    """Whether *token* ends a simple command."""
    return bool(token) and set(token) <= _SEPARATOR_CHARS


def _refuse_non_commands(tokens: list[str]) -> None:
    """Raise ``ValueError`` on an array assignment (``x=(...)``) or a function
    definition (``f() ...`` or ``function f ...``): their words read as a command
    but do not run. Also on a process substitution (``<(...)``), whose ``)``
    would split the words after it from their command."""
    command_position = True
    for previous, token in pairwise(["", *tokens]):
        if "<(" in token or ">(" in token:
            msg = "process substitution splits the command around it"
            raise ValueError(msg)
        array = previous.endswith("=") and token.startswith("(")
        definition = "()" in token or (previous.endswith("(") and token.startswith(")"))
        # ``function`` is a keyword only in command position.
        keyword = command_position and token == _FUNCTION_KEYWORD
        command_position = is_separator(token) or (
            command_position and token in _BEFORE_COMMAND
        )
        if array or definition or keyword:
            msg = "array assignment or function definition, not a command"
            raise ValueError(msg)


def _without_redirections(tokens: list[str]) -> list[str]:
    """*tokens* without each redirection operator and its operand: neither is a
    word of the command. For masked tokens only, where a quoted ``>`` does not
    look like the operator."""
    kept: list[str] = []
    operand_due = False
    for token in tokens:
        redirection = _REDIRECTION_RE.fullmatch(token)
        is_operand = operand_due and not is_separator(token)
        operand_due = redirection is not None
        if redirection:
            if redirection["separator"]:
                kept.append(redirection["separator"])
        elif not is_operand:
            kept.append(token)
    return kept


def _is_operator(token: str) -> bool:
    return bool(token) and set(token) <= PUNCTUATION_CHARS


def _refuse_split_commands(tokens: list[str]) -> None:
    """Raise ``ValueError`` when words follow a ``)`` that does not end a
    subshell, because they would be read as a command of their own.

    A ``)`` ends a subshell only when its ``(`` was in command position. Any
    other is taken to close a substitution, an unmatched one included: a heredoc
    inside ``$(...)`` splits the two into separate texts.
    """
    subshells: list[bool] = []  # per open ``(``: whether it was in command position
    command_position = True
    split = False
    for token in tokens:
        if not _is_operator(token):
            if split:
                msg = "words after a substitution are split from their command"
                raise ValueError(msg)
            command_position = command_position and token in _BEFORE_COMMAND
            continue
        for char in token:
            if char == "(":
                subshells.append(command_position)
            elif char == ")":
                split = not (subshells and subshells.pop())
            else:
                split = False
            command_position = True


def _refuse_split_backticks(tokens: list[str]) -> None:
    """:func:`_refuse_split_commands` for backticks: raise ``ValueError`` when
    words follow a backtick substitution that holds an operator, or when one
    does not close."""
    inside = operator_inside = split = False
    for token in tokens:
        if _is_operator(token):
            operator_inside = operator_inside or inside
            split = False
        elif split:
            break
        elif token.count(BACKTICK) % 2:
            split = inside and operator_inside
            inside = not inside
            operator_inside = False
    else:
        if not inside:
            return
    msg = "words after a substitution are split from their command"
    raise ValueError(msg)


def strict_tokens(tokens: list[str]) -> list[str]:
    """The masked *tokens* of a command without their redirections. Raises
    ``ValueError`` on syntax whose words may not be the command that runs."""
    _refuse_non_commands(tokens)
    tokens = _without_redirections(tokens)
    _refuse_split_commands(tokens)
    _refuse_split_backticks(tokens)
    return tokens
