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

A character pass (:class:`_CommandScanner`) runs before :mod:`shlex`. It strips
comments, so a comment never swallows the newline after it: ``shlex`` consumes
the newline that ends a trailing comment, which would merge the next line into
the current simple command (#3029, #4050). It splits heredoc bodies out of the
text, so each body is tokenised on its own and in place (#4149): a stray quote
in a body (``don't``) never pairs with a quote outside it, and the commands
after the body are still seen. Line continuations are joined, as bash joins
them, in the ``<<`` operator, the delimiter word and the terminator of a body
with an unquoted delimiter. A body that does not tokenise has them joined before
its quotes are blanked, except on a line holding a ``#``. It blanks an fd number
that touches a redirection operator (``2>f``), so the number is not an argument.
It replaces a redirect operand that is quoted punctuation (``>'|'``) with a
placeholder word, so the filename does not read as a separator. Every consumer
therefore gets :func:`line_segments`.

Two consumers use it, and they err in opposite directions. The Bash PreToolUse
guards over-detect on purpose: a heredoc body can be a script they run.
``cw queue peek`` (#4151) must take only a real ``gh pr create`` invocation for
a PR create, so it passes ``heredoc_bodies=False``, which makes a body data, and
``operators_only=True``, which keeps quoted or escaped punctuation (``';'``,
``\\|``) inside its word, drops redirections with their operands, follows only a
``bash -c`` script that is known to run, and refuses what this scanner cannot
read for certain: array assignments, function definitions, process substitutions,
dollar quoting, extended globs, words after a substitution and an unclear
``${...}``. Both defaults keep the guards byte-identical.

Known heredoc gaps, each of which can leave a command unseen (see
``config/CONFIG_REFERENCE.md``):

- A heredoc opened inside a double-quoted ``$(...)`` or backtick substitution is
  not recognised.
- A ``<<`` outside ``((`` that is not a heredoc (``$[1<<2 ]``) is read as one.
- In a body with an unquoted delimiter, two stray quotes can pair around a
  ``$(...)``.
- A terminator written ``EOF)``, closing an unquoted ``$(...)``, or with the
  closing backtick on the same line, is not seen, so the rest of the command is
  read as the body.
- A ``((`` that bash reads as two nested subshells is counted as arithmetic, so
  a heredoc inside it is not recognised.
- An unbalanced ``((`` inside a parameter expansion (``${x#((}``) is counted as
  arithmetic and never closes, so no later heredoc is recognised.
- Backslash escapes in a ``$'...'`` delimiter are not decoded, so its
  terminator is not seen.
- An unquoted delimiter that contains ``$(...)`` is cut at the ``(``, so its
  terminator is not seen and the rest of the command is read as the body: two
  such heredocs with stray quotes can hide the command between them.
- Heredocs opened in different shell scopes share one queue: in
  ``cat <<OUT $(cat <<IN``, bash reads the ``IN`` body first, but the bodies are
  read here in the order their openers appear, so a stray quote in each can pair
  around a command between them.

This scanner is not a shell parser, so the list of known gaps is not
exhaustive: another form that misleads heredoc detection can leave the commands
after it unchecked.
"""

from __future__ import annotations

import re
import shlex
from itertools import pairwise
from typing import TYPE_CHECKING, Final, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
_EVAL: Final = "eval"
# Shell options known to leave a ``-c`` script running. ``-n``, ``-D``, ``-o``,
# ``--version`` and the rest can stop it, so ``operators_only`` follows no script
# behind an option that is not listed.
_RUNNING_SHELL_OPTION_RE: Final = re.compile(
    r"-[abcefhilmuvxBCEHPT]+|--(?:login|noprofile|norc|posix)"
)
_END_OF_OPTIONS: Final = "--"
# A shell also ends its options at a lone ``-``; a lone ``+`` it skips.
_SHELL_END_OF_OPTIONS: Final = frozenset({_END_OF_OPTIONS, "-"})
# Shell option letters that take a value (``-o pipefail``, ``+O extglob``).
_SHELL_VALUE_OPTIONS: Final = ("o", "O")
# Long shell options that take a separate value (bash, then zsh).
_SHELL_VALUE_LONG_OPTIONS: Final = frozenset({"--rcfile", "--init-file", "--emulate"})
# The gate job runner (#4267): its ``--command`` string is a script that
# ``gate_slot`` hands to ``bash -c``, so the guards scan it like one.
_GATE_JOB_SCRIPT: Final = "gate_job.py"
_GATE_JOB_VARIABLES: Final = frozenset({"$GATE_JOB", "${GATE_JOB}"})
_GATE_JOB_RUN: Final = "run"
_GATE_JOB_COMMAND_OPTION: Final = "--command"
_GATE_JOB_COMMAND_PREFIX: Final = "--command="
_PYTHON_RE: Final = re.compile(r"python(?:3(?:\.[0-9]+)?)?")
# ``bash -c "bash -c '...'"`` is followed this many levels, then given up on.
# Heredoc bodies reuse the bound: a body is read as a script of its own, and
# one nested this deep is read without heredoc detection.
MAX_NESTING: Final = 2
# Newline is punctuation rather than whitespace so each line is its own segment.
# Comments are removed by :class:`_CommandScanner` before this lexer runs, so
# ``#`` is an ordinary character here and never swallows a newline.
_PUNCTUATION: Final = "();<>|&\n"
_SEPARATOR_CHARS: Final = frozenset("();|&\n")
# A redirection operator, with the separator glued to it, if any (``)>``).
_REDIRECTION_RE: Final = re.compile(
    r"(?P<separator>[();|&\n]*?)(?:&>>?|<<<|<<|<>|<&|>&|>>|>\||[<>])"
)
# A ``#`` starts a comment only at the start of a word. The same characters end
# an unquoted heredoc delimiter word.
_WORD_START_CHARS: Final = frozenset(" \t\r\n;&|()<>")
# A digit word touching ``<``/``>`` is that redirection's fd (``2>f``); ``2 >f``
# passes ``2`` as an argument, and ``1<(cmd)`` is a word, not a redirection.
# Line continuations inside the digits and before the operator are skipped, as
# bash joins them away (``1\<newline>2>f`` is ``12>f``).
_FD_NUMBER_RE: Final = re.compile(r"[0-9](?:(?:\\\n)*[0-9])*(?=(?:\\\n)*[<>](?!\())")
# What may stand between a redirection operator and its operand (``>& 1``).
_OPERATOR_GAP_CHARS: Final = frozenset(" \t&")
_CONTINUATION: Final = "\\\n"
# Stands for a redirect operand made only of punctuation: ``shlex`` drops the
# quotes of ``>'|'``, and the filename would then split the command.
_PUNCTUATION_CHARS: Final = frozenset(_PUNCTUATION)
_OPERAND_PLACEHOLDER: Final = "_"
# ``operators_only``: private-use stand-ins for punctuation that is part of a
# word, so ``';'`` does not split a command the way ``;`` does.
_FIRST_STAND_IN: Final = 0xE000
# A quoted backtick is masked too, so only an unquoted one marks a substitution.
_BACKTICK: Final = "`"
_MASKED_CHARS: Final = _PUNCTUATION + _BACKTICK
_MASK: Final = str.maketrans(
    {char: chr(_FIRST_STAND_IN + i) for i, char in enumerate(_MASKED_CHARS)}
)
_UNMASK: Final = str.maketrans(
    {chr(_FIRST_STAND_IN + i): char for i, char in enumerate(_MASKED_CHARS)}
)
_FUNCTION_KEYWORD: Final = "function"
# Words after which the next word is still in command position.
OPENING_KEYWORDS: Final = frozenset(
    {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
)
# ``operators_only``: the words after which ``function`` is still a keyword.
_BEFORE_COMMAND: Final = OPENING_KEYWORDS | {"time", "-p", "--", "coproc"}
_BLANKS: Final = frozenset(" \t")
_QUOTES: Final = frozenset("'\"")
# ``operators_only``: ``$'...'`` decodes escapes and ``$"..."`` is translated,
# and neither :mod:`shlex` nor the quote tracking here does that.
_DOLLAR_QUOTES: Final = frozenset({"$'", '$"'})
# ``operators_only``: the words inside these are a pattern, but ``shlex`` splits
# them on ``(`` and ``|`` as it would commands.
_EXTENDED_GLOBS: Final = frozenset({"@(", "?(", "*(", "+(", "!("})
# Inside double quotes a backslash escapes only these (and a newline).
_DOUBLE_QUOTE_ESCAPABLE: Final = frozenset('$`"\\')
_QUOTING_RE: Final = re.compile(r"""["'\\]""")
_HERE_STRING: Final = "<<<"
_HEREDOC_OPERATOR: Final = "<<"
_ARITHMETIC_OPEN: Final = "(("


class _Heredoc(NamedTuple):
    """A heredoc opened on the current line, whose body is read at its end."""

    delimiter: str  # after quote removal
    strip_tabs: bool  # ``<<-``: leading tabs are ignored on the terminator
    expands: bool  # unquoted delimiter: backslash-newline joins body lines


def _ends_in_continuation(line: str) -> bool:
    """Whether *line* ends in an odd number of backslashes."""
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def _skip_continuations(command: str, index: int) -> int:
    """The index of the first character at or after *index* that bash reads.

    Bash removes backslash-newline before it reads an operator or an unquoted
    or double-quoted word. Not for use inside single quotes.
    """
    while command.startswith(_CONTINUATION, index):
        index += len(_CONTINUATION)
    return index


def _single_quoted(command: str, start: int) -> tuple[str, int] | None:
    """The text from *start* to the closing ``'`` and the index past it, or None
    when the line ends first."""
    end = command.find("'", start)
    if end == -1 or command.find("\n", start, end) != -1:
        return None
    return command[start:end], end + 1


def _double_quoted(command: str, start: int) -> tuple[str, int] | None:
    """The text from *start* to the closing ``"``, escapes removed, and the index
    past it, or None when the line ends first."""
    pieces: list[str] = []
    index = _skip_continuations(command, start)
    while index < len(command):
        char = command[index]
        if char == '"':
            return "".join(pieces), index + 1
        if char == "\n":
            break
        if char == "\\" and command[index + 1 : index + 2] in _DOUBLE_QUOTE_ESCAPABLE:
            index += 1
            char = command[index]
        pieces.append(char)
        index = _skip_continuations(command, index + 1)
    return None


def _read_word(command: str, start: int) -> tuple[str, bool, int] | None:
    """The word at *start* after bash quote removal, whether any of it was
    quoted, and the index past it. None when there is no word or a quote in it
    does not close.

    One pass, so linear in the word length.
    """
    pieces: list[str] = []
    quoted = False
    index = _skip_continuations(command, start)
    while index < len(command) and command[index] not in _WORD_START_CHARS:
        char = command[index]
        after = _skip_continuations(command, index + 1)
        if char == "$" and command[after : after + 1] in _QUOTES:
            index = after  # ``$'EOF'`` and ``$"EOF"``: the ``$`` is quoting too
        elif char in _QUOTES:
            read = _single_quoted if char == "'" else _double_quoted
            part = read(command, index + 1)
            if part is None:
                return None
            pieces.append(part[0])
            index = _skip_continuations(command, part[1])
            quoted = True
        else:
            if char == "\\":
                quoted = True
                index += 1
            pieces.append(command[index : index + 1])
            index = _skip_continuations(command, index + 1)
    return ("".join(pieces), quoted, index) if pieces else None


def _read_opener(command: str, start: int) -> _Heredoc | None:
    """The heredoc whose ``<<`` ends just before *start*, or None when no
    delimiter word follows."""
    index = _skip_continuations(command, start)
    strip_tabs = command.startswith("-", index)
    index = _skip_continuations(command, index + 1 if strip_tabs else index)
    while command[index : index + 1] in _BLANKS:
        index = _skip_continuations(command, index + 1)
    word = _read_word(command, index)
    if word is None:
        return None
    delimiter, quoted, _ = word
    return _Heredoc(delimiter, strip_tabs, expands=not quoted)


def _read_line(command: str, start: int, *, join: bool) -> tuple[str, int]:
    """The line at *start* and the index past it; with *join*, the logical line
    that its line continuations make."""
    pieces: list[str] = []
    position = start
    while True:
        newline = command.find("\n", position)
        if newline == -1:
            pieces.append(command[position:])
            return "".join(pieces), len(command)
        line = command[position:newline]
        position = newline + 1
        if not (join and _ends_in_continuation(line)):
            pieces.append(line)
            return "".join(pieces), position
        pieces.append(line[:-1])


def _read_heredoc(command: str, start: int, heredoc: _Heredoc) -> tuple[str, str, int]:
    """The body of *heredoc* starting at *start*, its terminator line, and the
    index past that line.

    The terminator is a whole line equal to the delimiter, either as written or,
    when ``<<-``, after its leading tabs are removed. In an expanding body the
    line compared is the logical one, so a terminator split by a line
    continuation counts and a line joined to the one before it cannot terminate.
    With no terminator the body is the rest of *command*, as in bash, and the
    terminator line is empty.
    """
    position = start
    while position < len(command):
        line, following = _read_line(command, position, join=heredoc.expands)
        stripped = line.lstrip("\t") if heredoc.strip_tabs else line
        if heredoc.delimiter in (line, stripped):
            return command[start:position], line, following
        position = following
    return command[start:], "", len(command)


class _CommandScanner:
    """One pass over a command: comments, line continuations, heredoc bodies, fd
    numbers and punctuation redirect operands.

    A ``#`` starts a comment only when it is unquoted, unescaped and at the
    start of a word, so ``$#``, ``${#arr[@]}`` and ``a#b`` survive. A comment is
    dropped up to, but not including, its newline. Outside single quotes a
    backslash escapes one character, and a backslash-newline is a line
    continuation and is removed without changing the word-start state.

    With *find_heredocs*, the text is split at each newline that ends a line
    carrying heredoc openers: :meth:`scan` returns ``(text, bodies)`` parts, the
    stripped text up to and including that newline and the bodies that follow
    it, with the terminator lines dropped. Splitting happens only at an
    unquoted, unescaped newline, so every part starts and ends with clean quote
    state.

    With *keep_terminators* each terminator line is returned as a body of its
    own. That is for text that is itself a heredoc body: bash expands the whole
    of the outer body, so a nested "terminator" such as ``$(cmd)`` still runs.

    Without *strip_comments* a ``#`` is always an ordinary character. That is for
    a body whose quotes were blanked, where a quoted ``#`` would otherwise start
    a comment and hide the rest of its line.

    With *mask_quoted*, quoted and escaped punctuation is replaced by its
    stand-in, which :func:`_tokenise` turns back after splitting, and a ``${...}``
    whose end this pass cannot tell raises ``ValueError``, as does an unquoted
    ``$'``, ``$"`` or extended glob opener.
    """

    def __init__(
        self,
        command: str,
        *,
        find_heredocs: bool,
        keep_terminators: bool,
        strip_comments: bool,
        mask_quoted: bool,
    ) -> None:
        self._command = command
        self._mask_quoted = mask_quoted
        self._strip_comments = strip_comments
        self._find_heredocs = find_heredocs
        self._keep_terminators = keep_terminators
        self._out: list[str] = []
        self._parts: list[tuple[str, list[str]]] = []
        self._pending: list[_Heredoc] = []
        self._quote = ""
        self._word_start = True
        # True after ``<``/``>`` until the operand: a digit word there is that
        # operand (the ``1`` in ``>&1>f``), not the next redirection's fd.
        self._operand_due = False
        self._arithmetic = 0
        self._expansions = 0  # open ``${``, counted only with *mask_quoted*

    def scan(self) -> list[tuple[str, list[str]]]:
        """The ``(stripped text, heredoc bodies after it)`` parts of the command."""
        index = 0
        size = len(self._command)
        while index < size:
            index = self._step(index)
        self._parts.append(("".join(self._out), []))
        return self._parts

    def _keep(self, index: int, width: int) -> int:
        """Append ``command[index:index + width]`` and return the index after it."""
        self._out.append(self._command[index : index + width])
        return index + width

    def _keep_literal(self, index: int, width: int) -> int:
        """:meth:`_keep` for text that is quoted or escaped."""
        end = self._keep(index, width)
        if self._mask_quoted:
            self._out[-1] = self._out[-1].translate(_MASK)
        return end

    def _track_expansion(self, index: int) -> None:
        """Count ``${`` and ``}``, and refuse an expansion that holds a quote, or
        an unquoted blank or operator. Bash reads those as part of the word, or
        nests the quotes, and this pass does neither."""
        char = self._command[index]
        if self._quote == "'":
            return
        if char == "$" and self._command.startswith(
            "{", _skip_continuations(self._command, index + 1)
        ):
            self._expansions += 1
        elif not self._expansions:
            return
        elif char == "}":
            self._expansions -= 1
        elif char in _QUOTES or (not self._quote and char in _WORD_START_CHARS):
            msg = "parameter expansion whose end is unclear"
            raise ValueError(msg)

    def _refuse_unreadable(self, index: int) -> None:
        """Refuse an unquoted ``$'``, ``$"`` or extended glob opener."""
        following = _skip_continuations(self._command, index + 1)
        pair = self._command[index] + self._command[following : following + 1]
        if pair in _DOLLAR_QUOTES:
            msg = "dollar quoting, whose words are unclear"
            raise ValueError(msg)
        if pair in _EXTENDED_GLOBS:
            msg = "extended glob, whose words are a pattern"
            raise ValueError(msg)

    def _step(self, index: int) -> int:
        char = self._command[index]
        if self._mask_quoted:
            self._track_expansion(index)
        # Not from a continuation: the lookahead would skip all that follow, at
        # each one. ``_escape`` drops the pair and the operand stays due.
        if (
            self._operand_due
            and not self._quote
            and not self._command.startswith(_CONTINUATION, index)
        ):
            word = _read_word(self._command, index)
            if word and set(word[0]) <= _PUNCTUATION_CHARS:
                return self._placeholder(word[2])
        if char == "\\" and self._quote != "'":
            return self._escape(index)
        if self._quote:
            self._quote = "" if char == self._quote else self._quote
            return self._keep_literal(index, 1)
        return self._unquoted(index)

    def _placeholder(self, end: int) -> int:
        self._out.append(_OPERAND_PLACEHOLDER)
        self._word_start = False
        self._operand_due = False
        return end

    def _escape(self, index: int) -> int:
        if self._command[index + 1 : index + 2] == "\n":
            return index + 2
        self._word_start = False
        self._operand_due = False
        return self._keep_literal(index, 2)

    def _unquoted(self, index: int) -> int:
        command = self._command
        char = command[index]
        if char == "#" and self._word_start and self._strip_comments:
            newline = command.find("\n", index)
            return len(command) if newline == -1 else newline
        if self._mask_quoted:
            self._refuse_unreadable(index)
        if self._word_start and not self._operand_due:
            fd_number = _FD_NUMBER_RE.match(command, index)
            if fd_number:
                # A space, not nothing: removing the digits would glue ``a;2>f``
                # into one ``;>`` token and merge two segments.
                self._out.append(" ")
                return fd_number.end()
        if char == "<":
            return self._less_than(index)
        if char == "\n" and self._pending:
            return self._end_line(index)
        self._operand_due = char == ">" or (
            self._operand_due and char in _OPERATOR_GAP_CHARS
        )
        if char in "'\"":
            self._quote = char
            self._word_start = False
        else:
            self._word_start = char in _WORD_START_CHARS
            self._count_arithmetic(index)
        return self._keep(index, 1)

    def _less_than(self, index: int) -> int:
        command = self._command
        self._word_start = True
        self._operand_due = True
        second = _skip_continuations(command, index + 1)
        if command[second : second + 1] != "<":
            return self._keep(index, 1)
        third = _skip_continuations(command, second + 1)
        if command[third : third + 1] == "<":
            self._out.append(_HERE_STRING)
            return third + 1
        if self._find_heredocs and not self._arithmetic:
            heredoc = _read_opener(command, second + 1)
            if heredoc:
                self._pending.append(heredoc)
                # The delimiter word is left for the main loop to read.
                self._out.append(_HEREDOC_OPERATOR)
                return second + 1
        return self._keep(index, 1)

    def _end_line(self, index: int) -> int:
        position = self._keep(index, 1)
        bodies: list[str] = []
        for heredoc in self._pending:
            body, terminator, position = _read_heredoc(self._command, position, heredoc)
            bodies.append(body)
            if self._keep_terminators:
                bodies.append(terminator)
        self._parts.append(("".join(self._out), bodies))
        self._out = []
        self._pending = []
        # This newline never reaches the word-start update in ``_unquoted``, so
        # a ``#`` that opens the line after a terminator needs it set here.
        self._word_start = True
        self._operand_due = False
        return position

    def _count_arithmetic(self, index: int) -> None:
        char = self._command[index]
        if char == "(":
            if self._arithmetic or self._command.startswith(_ARITHMETIC_OPEN, index):
                self._arithmetic += 1
        elif char == ")" and self._arithmetic:
            self._arithmetic -= 1


def _is_separator(token: str) -> bool:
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
        command_position = _is_separator(token) or (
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
        is_operand = operand_due and not _is_separator(token)
        operand_due = redirection is not None
        if redirection:
            if redirection["separator"]:
                kept.append(redirection["separator"])
        elif not is_operand:
            kept.append(token)
    return kept


def _is_operator(token: str) -> bool:
    return bool(token) and set(token) <= _PUNCTUATION_CHARS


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
        elif token.count(_BACKTICK) % 2:
            split = inside and operator_inside
            inside = not inside
            operator_inside = False
    else:
        if not inside:
            return
    msg = "words after a substitution are split from their command"
    raise ValueError(msg)


def _tokenise(
    text: str, *, split_at_hash: bool, operators_only: bool
) -> list[list[str]]:
    """*text* split into simple commands. With *split_at_hash* a token starting
    with ``#`` also starts one, so a comment that was kept as text is not read as
    arguments of the command before it, while its words are still scanned."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    if operators_only:
        _refuse_non_commands(tokens)
        tokens = _without_redirections(tokens)
        _refuse_split_commands(tokens)
        _refuse_split_backticks(tokens)
    result: list[list[str]] = [[]]
    for token in tokens:
        if _is_separator(token):
            result.append([])
            continue
        word = token.translate(_UNMASK) if operators_only else token
        if split_at_hash and word.startswith("#"):
            result.append([word])
        else:
            result[-1].append(word)
    return [segment for segment in result if segment]


def _segments(
    command: str,
    depth: int,
    *,
    strip_comments: bool = True,
    heredoc_bodies: bool = True,
    operators_only: bool = False,
) -> list[list[str]]:
    result: list[list[str]] = []
    scanner = _CommandScanner(
        command,
        find_heredocs=depth < MAX_NESTING,
        keep_terminators=depth > 0,
        strip_comments=strip_comments,
        mask_quoted=operators_only,
    )
    for text, bodies in scanner.scan():
        result.extend(
            _tokenise(
                text,
                split_at_hash=not strip_comments,
                operators_only=operators_only,
            )
        )
        if not heredoc_bodies:
            # The body was split out of *text* and is data, not commands (#4151).
            continue
        for body in bodies:
            result.extend(
                _body_segments(
                    body,
                    depth + 1,
                    strip_comments=strip_comments,
                    operators_only=operators_only,
                )
            )
    return result


def _join_continuations(text: str) -> str:
    """*text* with continued lines joined, except a line that holds a ``#``: a
    comment does not continue, and joining one would glue the next line's first
    word onto it."""
    *lines, last = text.split("\n")
    pieces = [
        line[:-1] if _ends_in_continuation(line) and "#" not in line else f"{line}\n"
        for line in lines
    ]
    return "".join([*pieces, last])


def _body_segments(
    body: str, depth: int, *, strip_comments: bool, operators_only: bool
) -> list[list[str]]:
    try:
        return _segments(
            body,
            depth,
            strip_comments=strip_comments,
            operators_only=operators_only,
        )
    except ValueError:
        # A body is data or a script of its own: its stray quote must not
        # decide the verdict on the command around it. Comments stay: a ``#``
        # that was quoted must not hide a ``$(...)`` after it. ``_tokenise``
        # ends the command before each one. Continuations are joined first,
        # while their backslashes are still there to see.
        blanked = _QUOTING_RE.sub(" ", _join_continuations(body))
        return _segments(
            blanked, depth, strip_comments=False, operators_only=operators_only
        )


def line_segments(
    command: str, *, heredoc_bodies: bool = True, operators_only: bool = False
) -> list[list[str]]:
    """*command* as simple commands: token lists split on shell separators.

    Comments are stripped first and the tokeniser then treats ``#`` as an
    ordinary character, so every newline stays a segment boundary. Each heredoc
    body is tokenised on its own and its segments follow the line that opened
    it, so a stray quote in a body never raises and the commands after it are
    still seen. A digit word touching a redirection operator (``2>f``) is that
    redirection's fd and is not a token, unless it is itself the operand of the
    operator before it (``>&1>f``). Raises ``ValueError`` on an
    unterminated quote or escape outside the heredoc bodies, after reading the
    command again without heredoc detection.

    With *heredoc_bodies* False (#4151) a heredoc body is still recognised and
    split out of the command, but it yields no segments: its words are data, not
    commands. A consumer that must not take a body for a command (``queue_peek``)
    asks for this. The fallback pass is skipped and ``ValueError`` propagates,
    because the fallback reads bodies as commands.

    With *operators_only* True (#4151) only unquoted, unescaped punctuation is an
    operator, so ``echo ';' x`` is one segment, each redirection is dropped with
    its operand, and an array assignment or a function definition (either form)
    raises ``ValueError``. So do a process substitution, an unquoted ``$'``,
    ``$"`` or extended glob opener (``@(``), and a ``${...}`` that holds a quote,
    or an unquoted blank or operator.
    So does a command with more words after a ``$(...)``, or after a backtick
    substitution that holds an operator.
    """
    try:
        return _segments(
            command,
            0,
            heredoc_bodies=heredoc_bodies,
            operators_only=operators_only,
        )
    except ValueError:
        if not heredoc_bodies:
            raise
        # A ``<<`` that is not a heredoc (``$[1<<2 ]``, ``${x%<<}``) can start
        # a "body" inside a quoted string. Read the command again without
        # heredocs; depth MAX_NESTING does that and recurses no further.
        return _segments(command, MAX_NESTING, operators_only=operators_only)


def basename(token: str) -> str:
    """The last path component of *token* (``/usr/bin/git`` -> ``git``)."""
    return token.rsplit("/", 1)[-1]


def _running_dash_c_script(args: list[str]) -> str | None:
    """The script a shell's ``-c`` runs, or None unless every option up to
    ``-c`` is known to leave it running (``running_only``, #4151)."""
    for index, arg in enumerate(args):
        if not arg.startswith("-"):
            return None
        if not _RUNNING_SHELL_OPTION_RE.fullmatch(arg):
            return None
        if not arg.startswith("--") and "c" in arg[1:]:
            return args[index + 1] if index + 1 < len(args) else None
    return None


_REDIRECT_CHARS: Final = frozenset("<>&")


def without_redirects(tokens: list[str]) -> list[str]:
    """*tokens* minus redirections (``> file``, ``2>&1``) and their operands.

    A redirection is not an argument to the command, so ``git stash > /dev/null``
    is still a bare stash. A number is dropped only when it is the operand of an
    operator (``>&2``, ``2>&1``): the scanner already removed an fd number that
    touches its operator (``2>f``), so a number that survives before an operator
    is an argument (``git stash drop 1 >f``). In bash ``2 >& 1`` is likewise an
    argument followed by a redirection to fd 1.

    The operand check comes first: the token after an operator is always its
    operand, even one that reads like an operator.
    """
    kept: list[str] = []
    skip_operand = False
    for token in tokens:
        if skip_operand:
            skip_operand = False
        elif token and set(token) <= _REDIRECT_CHARS:
            skip_operand = True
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


def is_gate_job_token(token: str) -> bool:
    """Whether *token* names the gate job runner (#4267).

    Hooks see the raw command text, so the unexpanded ``$GATE_JOB`` /
    ``${GATE_JOB}`` variable the resolver fences set counts as well as the
    ``gate_job.py`` basename.
    """
    return token in _GATE_JOB_VARIABLES or basename(token) == _GATE_JOB_SCRIPT


def gate_job_command(args: list[str]) -> str | None:
    """The ``--command`` value the runner executes, from *args*, the words after
    a gate job token.

    The last one wins: ``gate_job.py`` parses with argparse, which keeps the
    last occurrence, so reading an earlier one would hide what actually runs.
    """
    command: str | None = None
    for index, arg in enumerate(args):
        if arg == _GATE_JOB_COMMAND_OPTION:
            command = args[index + 1] if index + 1 < len(args) else None
        elif arg.startswith(_GATE_JOB_COMMAND_PREFIX):
            command = arg[len(_GATE_JOB_COMMAND_PREFIX) :]
    return command


def gate_job_run_args(segment: list[str]) -> list[str] | None:
    """The words after the script when *segment* is a ``gate_job.py run`` call.

    The script is the command word itself or the first argument of a
    ``python``/``python3`` interpreter. None for any other segment.
    """
    start = 1 if segment and _PYTHON_RE.fullmatch(basename(segment[0])) else 0
    if len(segment) <= start + 1 or not is_gate_job_token(segment[start]):
        return None
    if segment[start + 1] != _GATE_JOB_RUN:
        return None
    return segment[start + 2 :]


def _shell_scripts(args: list[str], *, running_only: bool) -> Iterator[str]:
    """The ``-c`` scripts of a shell called with *args*."""
    if running_only:
        script = _running_dash_c_script(args)
        if script is not None:
            yield script
        return
    # A redirection may sit between `-c` and its script.
    for candidate in dash_c_scripts(without_redirects(args)):
        if _is_parseable(candidate):
            yield candidate


# Why: a shell or `eval` is looked for at any position, not only the command
# word, so that a shell behind a runner the guard does not know is still
# inspected. The accepted cost: a printed example such as
# `printf '%s' bash -c '...'` is treated as a script.
def nested_scripts(segment: list[str], *, running_only: bool = False) -> Iterator[str]:
    """Scripts *segment* hands to ``bash -c`` (or another shell), ``eval``, or a
    gate job's ``--command`` (#4267: ``gate_slot`` runs it with ``bash -c``).

    One at a time: each ``eval`` word yields the whole suffix after it, so
    building them all first takes memory quadratic in the number of words. A
    ``-c`` reading that :func:`line_segments` cannot tokenise is dropped on its
    own, so one unparseable reading never hides the other reading of the same
    shell word (#4062).

    With *running_only* (#4151) a shell's script is yielded only when the shell
    is known to run it, and a gate job's ``--command`` is not followed: queue
    peek takes a doubt for no create.
    """
    for index, token in enumerate(segment):
        name = basename(token)
        if name == _EVAL:
            yield " ".join(segment[index + 1 :])
        elif name in _SHELLS:
            yield from _shell_scripts(segment[index + 1 :], running_only=running_only)
        elif not running_only and is_gate_job_token(token):
            script = gate_job_command(segment[index + 1 :])
            if script is not None:
                yield script


def any_nested_script(
    segment: list[str],
    matches: Callable[[str], bool],
    *,
    running_only: bool = False,
) -> bool:
    """Whether *matches* holds for a script *segment* hands to a shell or ``eval``.

    A script that raises ``ValueError`` ends the nested scan of this segment
    only (False), so its stray quote does not end the scan of the segments after
    it. The segment's later scripts are not built or tried: each ``eval`` word
    yields a suffix that fails the same way, which would be quadratic.
    """
    try:
        scripts = nested_scripts(segment, running_only=running_only)
        return any(matches(script) for script in scripts)
    except ValueError:
        return False


def command_matches(
    command: str,
    segment_predicate: Callable[[list[str]], bool],
    depth: int = 0,
    *,
    heredoc_bodies: bool = True,
    operators_only: bool = False,
) -> bool:
    """Whether *segment_predicate* holds for a segment of *command* or of a script
    it nests (``bash -c``, ``eval``, up to :data:`MAX_NESTING` levels).

    Raises ``ValueError`` on an unterminated quote or escape in *command*
    itself; a nested script with one ends the nested scan of its segment.
    *heredoc_bodies* and *operators_only* are passed to every level, so a nested
    script is read the same way (see :func:`line_segments`). *operators_only*
    also skips the script of a shell that may not run it (``bash -n -c``).
    """
    for segment in line_segments(
        command, heredoc_bodies=heredoc_bodies, operators_only=operators_only
    ):
        if segment_predicate(segment):
            return True
        if depth < MAX_NESTING and any_nested_script(
            segment,
            lambda script: command_matches(
                script,
                segment_predicate,
                depth + 1,
                heredoc_bodies=heredoc_bodies,
                operators_only=operators_only,
            ),
            running_only=operators_only,
        ):
            return True
    return False
