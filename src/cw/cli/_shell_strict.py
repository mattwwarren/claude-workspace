"""The ``operators_only`` checks of :mod:`cw.cli._shell_scan` (#4151).

``cw queue peek`` must take only a command that certainly runs for a PR create,
so its mode refuses a token stream that :mod:`shlex` would split into commands
bash does not run, and drops the words of the commands bash may skip. The guards
never call these checks. The shell vocabulary the
checks share with the scanner lives here too, so that this module imports
nothing from the scanner.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import Final, NamedTuple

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
_SUBSTITUTION_OPEN_RE: Final = re.compile(r"\$(?:\\\n)*\(|`")
# ``$(cat <<EOF``, the delimiter quoted or not: the substitution prints the body,
# so none of it is a command of the line around it.
_CAT_HEREDOC_RE: Final = re.compile(
    r"\$\([ \t]*cat[ \t]+<<(?P<strip>-?)[ \t]*"
    r"(?P<quote>['\"]?)(?P<delimiter>\w+)(?P=quote)[ \t]*\n"
)
# Bash joins a continued line of an unquoted body before it looks for the
# delimiter, so such a line does not terminate it.
_NOT_CONTINUED: Final = r"(?<!\\\n)"
_CLOSE_RE: Final = re.compile(r"\s*\)")
# The rest of a backtick substitution that holds no unescaped ``"``.
_BACKTICK_REST_RE: Final = re.compile(r'(?:\\.|[^\\`"])*`', re.DOTALL)
# What matters between the parentheses of a ``$(...)``, in the order tried.
# ``requoted`` is a string that holds a ``"`` and ends where bash ends it: a
# double-quoted one with no substitution or continuation inside, or a
# single-quoted one. ``unclear`` is whatever could hide the closing ``)``.
_PART_RE: Final = re.compile(
    r"""
    (?P<continuation>\\\n)
    | \\.
    | (?P<ansi>\$')
    | (?P<requoted>
          "(?: \\[^\n] | \$\{[^{}()"'`$\\]*\} | \$(?![({]) | [^"\\`$] )*"
        | '[^'"]*"[^']*'
      )
    | '[^']*'
    | \$\{[^{}()"'`]*\}
    | <<<
    | (?P<open>\()
    | (?P<close>\))
    | (?P<unclear>["'`]|<<|\$\{|(?<![^\s;&|()<>])(?:\#|case(?![\w-])))
    """,
    re.DOTALL | re.VERBOSE,
)
_UNCLEAR_PARTS: Final = ("continuation", "ansi", "unclear")
_UNCLEAR_SUBSTITUTION: Final = "quoted substitution whose end is unclear"
# The operators that may be glued into one punctuation token.
_OPERATOR_RE: Final = re.compile(r"\|\||&&|\|&|;;&|;;|;&|[\s\S]")
_OR: Final = "||"
_AND: Final = "&&"
# After these a newline continues the list.
_CONTINUING: Final = frozenset({_OR, _AND, "|", "|&"})
_ENDS_LIST: Final = frozenset({";", ";;", ";&", ";;&", "&", "\n"})
# The keywords that open a compound command, and the word that closes it.
_KEYWORD_GROUPS: Final = {
    "{": "}",
    "if": "fi",
    "while": "done",
    "until": "done",
    "for": "done",
    "select": "done",
    "case": "esac",
}
_KEYWORD_CLOSERS: Final = frozenset(_KEYWORD_GROUPS.values())
# The word that starts a body, and the closer of the compound it belongs to.
_BODY_OPENERS: Final = {"then": "fi", "do": "done"}
# Their ``do`` need not be in command position: ``for x do``.
_HEADER_KEYWORDS: Final = frozenset({"for", "select"})
_SUBSHELL_CLOSERS: Final = frozenset({")", BACKTICK})
_EXIT: Final = "exit"
_LAST_STATUS: Final = "$?"
_NUMBER_RE: Final = re.compile(r"[0-9]+")
_STATUS_MODULUS: Final = 256


class QuotedSubstitution(NamedTuple):
    """A substitution inside double quotes whose end is certain."""

    end: int  # the index past it
    opaque: bool  # its text would mislead the scanner: stand a word in for it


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


def _cat_heredoc_end(command: str, opening: re.Match[str]) -> int:
    """The index past the ``)`` after the body that *opening* starts."""
    tabs = r"\t*" if opening["strip"] else ""
    joined = "" if opening["quote"] else _NOT_CONTINUED
    terminator = re.compile(rf"^{joined}{tabs}{opening['delimiter']}$", re.MULTILINE)
    line = terminator.search(command, opening.end())
    closing = line and _CLOSE_RE.match(command, line.end())
    if not closing:
        raise ValueError(_UNCLEAR_SUBSTITUTION)
    return closing.end()


def _parentheses(command: str, start: int) -> QuotedSubstitution:
    """The substitution whose ``(`` ends just before *start*."""
    depth = 1
    requoted = False
    for part in _PART_RE.finditer(command, start):
        if any(part[name] for name in _UNCLEAR_PARTS):
            break
        requoted = requoted or bool(part["requoted"])
        depth += bool(part["open"]) - bool(part["close"])
        if not depth:
            return QuotedSubstitution(part.end(), opaque=requoted)
    raise ValueError(_UNCLEAR_SUBSTITUTION)


def quoted_substitution(command: str, index: int) -> QuotedSubstitution | None:
    """The substitution that opens at *index*, inside a double-quoted string of
    *command*, or None when none opens there.

    Bash quotes afresh inside a substitution, and the scanner keeps one quote
    state, so an inner ``"`` would read as the closing one and expose the text
    after it as commands. A substitution that holds one is opaque: the scanner
    reads none of it. So is a ``cat`` heredoc, whose body may hold anything.
    Raises ``ValueError`` when where it ends is unclear, which for a backtick
    substitution includes holding a ``"``.
    """
    opening = _SUBSTITUTION_OPEN_RE.match(command, index)
    if opening is None:
        return None
    if opening[0] == BACKTICK:
        rest = _BACKTICK_REST_RE.match(command, opening.end())
        if rest is None:
            raise ValueError(_UNCLEAR_SUBSTITUTION)
        return QuotedSubstitution(rest.end(), opaque=False)
    heredoc = _CAT_HEREDOC_RE.match(command, index)
    if heredoc:
        return QuotedSubstitution(_cat_heredoc_end(command, heredoc), opaque=True)
    return _parentheses(command, opening.end())


def _is_failure(status: str, operator: str) -> bool:
    """Whether ``exit`` *status*, after *operator*, is certainly a failure."""
    if status == _LAST_STATUS:
        return operator == _OR
    return bool(_NUMBER_RE.fullmatch(status)) and int(status) % _STATUS_MODULUS != 0


@dataclass
class _Group:
    """An open group or compound command, or the script itself."""

    closer: str
    fallback: bool = False  # right of a ``||`` whose list has not ended
    body: bool = False  # in a ``then``, loop or ``case`` body
    header: bool = False  # a ``for`` or ``select`` before its ``do``
    subshell: bool = False  # an ``exit`` here does not end the script
    # Where the words right of this list's first ``&&`` start: (text, index).
    branch: tuple[int, int] | None = None


class CertainCommands:
    """Drops the words bash may skip from the tokens of one script: the right
    side of a ``||``; everything from the ``then`` of an ``if`` to its ``fi``,
    or from the ``do`` of a loop to its ``done``; a ``case`` up to its ``esac``;
    all that follows an ``exit`` that may end the script successfully; and the
    right side of a ``&&`` whose list goes on to a ``||``.

    One instance reads one script. A heredoc splits a script into texts, and a
    group or a list stays open from one text to the next. A later ``||`` takes
    back words of earlier texts, so no list :meth:`keep` returns is final until
    the last text is read.
    """

    def __init__(self) -> None:
        self._groups = [_Group("")]
        self._command_position = True
        # The last operator, until a word follows it.
        self._operator = ""
        self._test = False  # inside ``[[ ]]``, where ``||`` is no list operator
        self._kept: list[list[str]] = []  # what keep() returned, per text
        self._exited = False
        # The operator before an ``exit`` whose status is the next word.
        self._status_after: str | None = None

    def keep(self, tokens: list[str]) -> list[str]:
        """*tokens* with every operator, and the words bash certainly reaches."""
        kept: list[str] = []
        self._kept.append(kept)
        for token in tokens:
            if not is_separator(token):
                if self._take_word(token):
                    kept.append(token)
                continue
            kept.append(token)
            self._status_after = None
            if not self._test:
                for operator in _OPERATOR_RE.findall(token):
                    self._take_operator(operator)
        return kept

    def _close(self, closer: str) -> bool:
        """Close the innermost group, if *closer* is what closes it."""
        if self._groups[-1].closer != closer:
            return False
        self._groups.pop()
        return True

    def _open(self, closer: str, *, body: bool = False, header: bool = False) -> None:
        subshell = self._groups[-1].subshell or closer in _SUBSHELL_CLOSERS
        self._groups.append(_Group(closer, body=body, header=header, subshell=subshell))

    def _mark_branch(self) -> None:
        """Note where the words right of a ``&&`` start, for the first one of
        its list."""
        group = self._groups[-1]
        if group.branch is None:
            group.branch = (len(self._kept) - 1, len(self._kept[-1]))

    def _drop_branch(self) -> None:
        """Take back the words kept since the list's first ``&&``: a ``||``
        follows, so bash may have skipped them and still succeeded."""
        group = self._groups[-1]
        if group.branch is None:
            return
        first, start = group.branch
        group.branch = None
        del self._kept[first][start:]
        for later in self._kept[first + 1 :]:
            later.clear()
        # Forget the emptied texts, so that no word is taken back twice.
        del self._kept[first + 1 : -1]

    def _end_list(self) -> None:
        self._groups[-1].fallback = False
        self._groups[-1].branch = None

    def _take_operator(self, operator: str) -> None:
        self._command_position = True
        if operator == "(":
            self._open(")")
        elif operator == ")":
            self._close(")")
        elif operator == _AND:
            self._mark_branch()
        elif operator == _OR:
            self._drop_branch()
            self._groups[-1].fallback = True
        elif operator in _ENDS_LIST and not (
            operator == "\n" and self._operator in _CONTINUING
        ):
            self._end_list()
        if operator != "\n":
            self._operator = operator

    def _take_word(self, word: str) -> bool:
        """Read *word*, and return whether bash certainly reaches it."""
        certain = not (
            self._exited or any(group.fallback or group.body for group in self._groups)
        )
        if self._status_after is not None:
            self._exited = not _is_failure(word, self._status_after)
            self._status_after = None
        operator, self._operator = self._operator, ""
        if self._test:
            self._test = word != "]]"
            self._command_position = not self._test
        elif self._command_position or (word == "do" and self._groups[-1].header):
            self._take_command_word(word, operator)
        if word.count(BACKTICK) % 2 and not self._close(BACKTICK):
            self._open(BACKTICK)
        return certain

    def _take_command_word(self, word: str, operator: str) -> None:
        closed = word in _KEYWORD_CLOSERS and self._close(word)
        if word in _KEYWORD_GROUPS:
            self._open(
                _KEYWORD_GROUPS[word],
                body=word == "case",
                header=word in _HEADER_KEYWORDS,
            )
        elif _BODY_OPENERS.get(word) == self._groups[-1].closer:
            self._groups[-1].body = True
            self._groups[-1].header = False
        elif word == _EXIT and not (self._exited or self._groups[-1].subshell):
            # Successful until a status word shows that it is not.
            self._exited = True
            self._status_after = operator
        self._test = word == "[["
        # ``} then`` and ``fi }`` need no separator.
        self._command_position = closed or word in _BEFORE_COMMAND


def strict_tokens(tokens: list[str], certain: CertainCommands) -> list[str]:
    """The masked *tokens* of a command without their redirections, and without
    the words *certain* finds bash may skip. Raises ``ValueError`` on syntax
    whose words may not be the command that runs."""
    _refuse_non_commands(tokens)
    tokens = _without_redirections(tokens)
    _refuse_split_commands(tokens)
    _refuse_split_backticks(tokens)
    return certain.keep(tokens)
