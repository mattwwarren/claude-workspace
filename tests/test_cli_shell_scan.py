"""Tests for ``cw.cli._shell_scan``, the quote-aware shell scanner (#1418).

Extracted from ``cw.cli.guard_hook_install`` (#3076) when ``cw guard-git-stash``
became the second guard to need it. ``tests/test_cli_guard_hook_install.py``
stays the end-to-end regression net for the extraction; these are the direct
tests of the helpers.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from cw.cli import _shell_scan
from cw.cli._shell_scan import (
    MAX_NESTING,
    any_nested_script,
    basename,
    command_matches,
    dash_c_scripts,
    gate_job_command,
    gate_job_run_args,
    is_gate_job_token,
    line_segments,
    nested_scripts,
)


def _starts_with(word: str) -> Callable[[list[str]], bool]:
    def _predicate(segment: list[str]) -> bool:
        return segment[:1] == [word]

    return _predicate


class TestLineSegments:
    """``line_segments`` is the comment-safe tokeniser (#3029): comments are
    stripped first, so a ``#`` comment never swallows the newline after it."""

    def test_splits_on_every_separator(self) -> None:
        assert line_segments("a b && c | d; e || f & g") == [
            ["a", "b"],
            ["c"],
            ["d"],
            ["e"],
            ["f"],
            ["g"],
        ]

    def test_newline_separates_segments(self) -> None:
        assert line_segments("a\nb c\n\nd") == [["a"], ["b", "c"], ["d"]]

    def test_subshell_parentheses_separate(self) -> None:
        assert line_segments("(a b) c") == [["a", "b"], ["c"]]

    def test_quoted_separators_stay_in_one_token(self) -> None:
        assert line_segments("echo 'a && b' \"c; d\"") == [["echo", "a && b", "c; d"]]

    def test_empty_command_has_no_segments(self) -> None:
        assert line_segments("") == []
        assert line_segments(" ; ; ") == []

    def test_trailing_comment_keeps_the_newline(self) -> None:
        assert line_segments("echo start # note\nx") == [["echo", "start"], ["x"]]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("echo $#\nx", [["echo", "$#"], ["x"]]),
            ("echo ${#arr[@]}\nx", [["echo", "${#arr[@]}"], ["x"]]),
            ("echo a#b\nx", [["echo", "a#b"], ["x"]]),
        ],
    )
    def test_hash_inside_a_word_is_not_a_comment(
        self, command: str, expected: list[list[str]]
    ) -> None:
        assert line_segments(command) == expected

    def test_quoted_and_escaped_hash_are_not_comments(self) -> None:
        assert line_segments("echo '# a' \"# b\" \\# c\nx") == [
            ["echo", "# a", "# b", "#", "c"],
            ["x"],
        ]

    def test_whole_line_comment_and_comment_after_separator_are_dropped(self) -> None:
        assert line_segments("# note\nreal cmd") == [["real", "cmd"]]
        assert line_segments("a;# note\nb") == [["a"], ["b"]]
        assert line_segments("a &&# note\nb") == [["a"], ["b"]]

    def test_apostrophe_inside_a_comment_does_not_raise(self) -> None:
        assert line_segments("echo hi # don't\nx") == [["echo", "hi"], ["x"]]

    def test_apostrophe_after_a_quoted_hash_still_closes_the_quote(self) -> None:
        assert line_segments("echo '#' # it's\nx") == [["echo", "#"], ["x"]]

    def test_backslash_newline_is_a_line_continuation(self) -> None:
        assert line_segments("until \\\npgrep x") == [["until", "pgrep", "x"]]
        assert line_segments('echo "a\\\nb"') == [["echo", "ab"]]
        assert line_segments("echo 'a\\\nb'") == [["echo", "a\\\nb"]]

    def test_continuation_keeps_word_start_state(self) -> None:
        assert line_segments("echo \\\n# c\nx") == [["echo"], ["x"]]

    def test_comment_free_input_tokenises_literally(self) -> None:
        assert line_segments("a b && c | d; e || f & g\n(h i) j") == [
            ["a", "b"],
            ["c"],
            ["d"],
            ["e"],
            ["f"],
            ["g"],
            ["h", "i"],
            ["j"],
        ]

    @pytest.mark.parametrize("command", ['echo "oops', "echo 'oops", "echo oops\\"])
    def test_unterminated_quote_or_escape_raises(self, command: str) -> None:
        with pytest.raises(ValueError, match=r"."):
            line_segments(command)


class TestHeredocs:
    """#4149: each heredoc body is tokenised on its own, in place, so a stray
    quote inside one never decides the verdict on the commands around it."""

    def test_body_is_scanned_in_textual_order(self) -> None:
        assert line_segments("a <<EOF\nb c\nEOF\nd") == [
            ["a", "<<", "EOF"],
            ["b", "c"],
            ["d"],
        ]

    def test_nested_terminator_inside_a_body_is_scanned(self) -> None:
        segments = line_segments("a <<EOF\nx <<'$(b c)'\n$(b c)\nEOF\nnext")
        assert ["b", "c"] in segments
        assert segments[-1] == ["next"]

    @pytest.mark.parametrize(
        "command",
        [
            "a <<EOF\ndon't\nEOF\nnext",
            "a <<'EOF'\ndon't\nEOF\nnext",
            'a <<"EOF"\ndon\'t\nEOF\nnext',
            "a <<\\EOF\ndon't\nEOF\nnext",
            "a << EOF\ndon't\nEOF\nnext",
            "a <<-EOF\n\tdon't\n\tEOF\nnext",
            "a <<A <<B\n'\nA\n\"\nB\nnext",
        ],
    )
    def test_unbalanced_body_does_not_hide_the_next_line(self, command: str) -> None:
        assert line_segments(command)[-1] == ["next"]

    def test_dash_heredoc_terminator_may_be_tab_indented(self) -> None:
        assert line_segments("a <<-EOF\n\tx\n\tEOF\nnext") == [
            ["a", "<<", "-EOF"],
            ["x"],
            ["next"],
        ]

    def test_dash_heredoc_terminator_may_equal_the_delimiter_unstripped(self) -> None:
        segments = line_segments("a <<-'\tEOF'\ndon't\n\tEOF\nnext\necho \\'")

        assert ["next"] in segments

    def test_plain_heredoc_terminator_must_not_be_indented(self) -> None:
        assert line_segments("a <<EOF\n\tEOF\nEOF\nnext") == [
            ["a", "<<", "EOF"],
            ["EOF"],
            ["next"],
        ]

    def test_unbalanced_body_is_still_scanned(self) -> None:
        assert "next" in line_segments("a <<EOF\ndon't next\nEOF")[-1]

    def test_blanked_retry_does_not_read_a_literal_hash_as_a_comment(self) -> None:
        # Blanking the quotes of ``'#'`` leaves the ``#`` at a word start.
        segments = line_segments("a <<EOF\ndon't\n'#' $(b c)\nEOF\nnext")

        assert ["b", "c"] in segments
        assert segments[-1] == ["next"]

    def test_blanked_retry_ends_the_command_before_a_comment(self) -> None:
        segments = line_segments("a <<EOF\nb c # d e\ndon't\nEOF\nnext")

        assert ["b", "c"] in segments
        assert ["#", "d", "e"] in segments
        assert segments[-1] == ["next"]

    def test_blanked_retry_joins_continuations_except_on_a_hash_line(self) -> None:
        segments = line_segments("a <<EOF\nb \\\nc\n# d \\\ne\ndon't\nEOF\nnext")

        assert ["b", "c"] in segments
        assert ["#", "d"] in segments
        assert ["e"] in segments
        assert segments[-1] == ["next"]

    def test_unterminated_heredoc_takes_the_rest_as_body(self) -> None:
        assert line_segments("a <<EOF\ndon't\nnext")[-1] == ["next"]

    def test_backslash_newline_in_an_unquoted_body_does_not_terminate_it(
        self,
    ) -> None:
        assert line_segments("a <<EOF\nx\\\nEOF\ndon't\nEOF\nnext")[-1] == ["next"]

    def test_quoted_delimiter_body_ends_despite_a_trailing_backslash(self) -> None:
        assert line_segments("a <<'EOF'\nx\\\nEOF\nnext") == [
            ["a", "<<", "EOF"],
            ["x"],
            ["next"],
        ]

    @pytest.mark.parametrize(
        ("word", "terminator"),
        [
            ('"\\$END"', "$END"),
            ('"\\`END"', "`END"),
            ('"a\\"b"', 'a"b'),
            ('"a\\\\b"', "a\\b"),
            ('"a\\b"', "a\\b"),
            ("'a\\$b'", "a\\$b"),
            ("a\\ b", "a b"),
            ("E'O'\"F\"", "EOF"),
            ("$'EOF'", "EOF"),
            ('$"EOF"', "EOF"),
        ],
    )
    def test_delimiter_quote_removal_matches_bash(
        self, word: str, terminator: str
    ) -> None:
        # A missed terminator takes the rest as body, and the last segment is
        # then the blanked ``#`` line instead of ``next``.
        command = f"a <<{word}\ndon't\n{terminator}\nnext\n# '"

        assert line_segments(command)[-1] == ["next"]

    # A missed or wrong terminator leaves a stray quote in the body, and the
    # last segment is then the blanked ``#`` line instead of ``next``.
    @pytest.mark.parametrize(
        "command",
        [
            "a <\\\n<EOF\ndon't\nEOF\nnext\n# '",
            "a <<\\\n-EOF\n\tdon't\n\tEOF\nnext\n# '",
            "a <<-\\\n EOF\n\tdon't\n\tEOF\nnext\n# '",
            "a <<E\\\nOF\nE\ndon't\nEOF\nnext\n# '",
            "a <<\"E\\\nOF\"\ndon't\nEOF\nnext\n# '",
            "a <<$\\\n'EOF'\ndon't\nEOF\nnext\n# '",
            "a <<EOF\ndon't\nE\\\nOF\nnext\n# '",
            "a <<EOF\ndon't\nE\\\nO\\\nF\nnext\n# '",
            "a <<-EOF\ndon't\n\tE\\\nOF\nnext\n# '",
            "a <<-EOF\ndon't\n\t\\\n\tEOF\nnext\n# '",
        ],
    )
    def test_line_continuations_are_joined_around_a_heredoc(self, command: str) -> None:
        assert line_segments(command)[-1] == ["next"]

    @pytest.mark.parametrize(
        "command",
        [
            # The joined line has extra text.
            "a <<EOF\nE\\\nOFx\ndon't\nEOF\nnext\n# '",
            # ``<<-`` strips tabs from the start of the joined line only.
            "a <<-EOF\nE\\\n\tOF\ndon't\nEOF\nnext\n# '",
            # A quoted delimiter keeps physical lines.
            "a <<'EOF'\nE\\\nOF\ndon't\nEOF\nnext\n# '",
            # A continuation is not quoting, so this body still expands.
            "a <<E\\\nOF\nx\\\nEOF\ndon't\nEOF\nnext\n# '",
        ],
    )
    def test_joined_lines_that_do_not_terminate_a_heredoc(self, command: str) -> None:
        assert line_segments(command)[-1] == ["next"]

    def test_split_here_string_is_not_a_heredoc(self) -> None:
        assert line_segments("a <<\\\n<EOF\nb") == [["a", "<<<", "EOF"], ["b"]]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("a <<'x\ny'\nb", [["a", "<<", "x\ny"], ["b"]]),
            ('a <<"x\ny"\nb', [["a", "<<", "x\ny"], ["b"]]),
            ("a << \nb", [["a", "<<"], ["b"]]),
        ],
    )
    def test_opener_without_a_delimiter_word_opens_no_heredoc(
        self, command: str, expected: list[list[str]]
    ) -> None:
        assert line_segments(command) == expected

    @pytest.mark.parametrize("command", ["a <<'x", 'a <<"x'])
    def test_delimiter_quote_that_never_closes_raises(self, command: str) -> None:
        with pytest.raises(ValueError, match=r"."):
            line_segments(command)

    def test_here_string_is_not_a_heredoc(self) -> None:
        assert line_segments("a <<<EOF\nb\nEOF\nc") == [
            ["a", "<<<", "EOF"],
            ["b"],
            ["EOF"],
            ["c"],
        ]

    def test_arithmetic_shift_is_not_a_heredoc(self) -> None:
        # No quotes here: a misread opener would then drop the terminator line
        # without raising, whereas with quotes the retry would repair it.
        assert line_segments("(( x << y ))\nb\ny\nc") == [
            ["x", "<<", "y"],
            ["b"],
            ["y"],
            ["c"],
        ]

    def test_comment_right_after_a_terminator_is_a_comment(self) -> None:
        assert line_segments("a <<EOF\nx\nEOF\n# note\nnext") == [
            ["a", "<<", "EOF"],
            ["x"],
            ["next"],
        ]

    def test_unterminated_quote_outside_a_body_still_raises(self) -> None:
        with pytest.raises(ValueError, match=r"."):
            line_segments("a <<EOF\nx\nEOF\necho 'oops")

    def test_many_unterminated_openers_do_not_recurse_without_bound(self) -> None:
        command = "\n".join(f"x <<d{i}" for i in range(3000))

        assert len(line_segments(command)) == 3000


class TestFdNumbers:
    """#4149: a digit word touching ``<``/``>`` is that redirection's fd."""

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("tool 1>f 2>&1", [["tool", ">", "f", ">&", "1"]]),
            ("a;2>f b", [["a"], [">", "f", "b"]]),
            # A number that is itself an operator's operand stays.
            ("tool >&1>f", [["tool", ">&", "1", ">", "f"]]),
            ("tool >& \\\n1>f", [["tool", ">&", "1", ">", "f"]]),
            ("tool <&0<f", [["tool", "<&", "0", "<", "f"]]),
            # The operand ends the redirection; a later fd number is dropped.
            ("tool >f 2>g", [["tool", ">", "f", ">", "g"]]),
            ("tool >'f' & 2>g", [["tool", ">", "f"], [">", "g"]]),
            ("tool >\\f\n2>g", [["tool", ">", "f"], [">", "g"]]),
        ],
    )
    def test_adjacent_fd_number_is_not_a_token(
        self, command: str, expected: list[list[str]]
    ) -> None:
        assert line_segments(command) == expected

    @pytest.mark.parametrize(
        ("command", "kept"),
        [
            ("tool 1 >f", "1"),
            ('tool "1">f', "1"),
            ("tool \\1>f", "1"),
            ("tool 1&>f", "1"),
            ("tool 1<(x)", "1"),
            ("tool a1>f", "a1"),
        ],
    )
    def test_other_digits_before_a_redirect_stay_arguments(
        self, command: str, kept: str
    ) -> None:
        assert line_segments(command)[0][1] == kept

    @pytest.mark.parametrize(
        "operand", ["'|'", "';'", '"&&"', "\\|", "\\;", "'('", "$';'", "\\\n'|'"]
    )
    def test_quoted_punctuation_operand_stays_in_its_segment(
        self, operand: str
    ) -> None:
        # ``shlex`` drops the quotes, so the filename would read as a separator.
        assert line_segments(f"a >{operand} b") == [["a", ">", "_", "b"]]

    def test_continued_operand_is_still_replaced(self) -> None:
        assert line_segments("tool >\\\n\\\n'|' x") == [["tool", ">", "_", "x"]]

    def test_continuations_before_an_operand_are_not_each_looked_past(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A lookahead at every continuation skips all the rest: quadratic.
        real = _shell_scan._read_word
        calls: list[int] = []

        def counting(command: str, start: int) -> tuple[str, bool, int] | None:
            calls.append(start)
            return real(command, start)

        monkeypatch.setattr(_shell_scan, "_read_word", counting)
        counts: list[int] = []
        for continuations in (5, 50):
            calls.clear()
            line_segments("echo >" + "\\\n" * continuations + "f")
            counts.append(len(calls))

        assert counts[0] == counts[1]


class TestBasename:
    @pytest.mark.parametrize(
        ("token", "expected"),
        [
            ("tool", "tool"),
            ("/usr/bin/tool", "tool"),
            (".venv/bin/pre-commit", "pre-commit"),
            ("a/", ""),
            ("", ""),
        ],
    )
    def test_basename(self, token: str, expected: str) -> None:
        assert basename(token) == expected


class TestDashCScript:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["-c", "echo hi"], "echo hi"),
            (["-lc", "echo hi"], "echo hi"),
            (["--norc", "-c", "echo hi"], "echo hi"),
            (["-e", "-c", "x"], "x"),
            (["-o", "pipefail", "-c", "x"], "x"),
            (["+o", "posix", "-c", "x"], "x"),
            (["-O", "extglob", "-c", "x"], "x"),
            (["+O", "extglob", "-c", "x"], "x"),
            (["-euo", "pipefail", "-c", "x"], "x"),
            (["-co", "pipefail", "x"], "x"),
            (["-c", "-o", "pipefail", "x"], "x"),
            (["-c", "--", "x"], "x"),
        ],
    )
    def test_finds_the_script(self, args: list[str], expected: str) -> None:
        assert dash_c_scripts(args) == [expected]

    @pytest.mark.parametrize(
        "args",
        [
            [],
            ["-c"],
            ["-lc"],
            ["-e"],
            ["--command", "x"],
            ["script.sh", "-c", "x"],
            ["-o", "pipefail", "script.sh"],
            ["-c", "-o", "pipefail"],
            ["-o"],
            # bash takes ``-c`` as the option name and runs nothing.
            ["-o", "-c", "echo hi"],
        ],
    )
    def test_no_script(self, args: list[str]) -> None:
        assert dash_c_scripts(args) == []

    @pytest.mark.parametrize(
        "args",
        [
            ["-oc", "pipefail", "pkill x"],
            ["-eoc", "pipefail", "pkill x"],
            ["-eox", "pipefail", "-c", "pkill x"],
            ["-Oc", "extglob", "pkill x"],
            ["-oo", "pipefail", "errexit", "-c", "pkill x"],
        ],
    )
    def test_each_value_letter_in_a_cluster_takes_a_value(
        self, args: list[str]
    ) -> None:
        assert "pkill x" in dash_c_scripts(args)

    @pytest.mark.parametrize(
        "args",
        [
            ["-oerrexit", "-c", "pkill x"],
            ["-coerrexit", "pkill x"],
            ["-coerrexit", "pkill x", "arg0"],
            ["-c", "-onomatch", "pkill x"],
        ],
    )
    def test_attached_option_name_takes_no_value(self, args: list[str]) -> None:
        """zsh reads the rest of an ``-o`` cluster as the option name."""
        assert "pkill x" in dash_c_scripts(args)


class TestNestedScripts:
    def test_eval_joins_its_arguments(self) -> None:
        assert list(nested_scripts(["eval", "tool", "status"])) == ["tool status"]

    @pytest.mark.parametrize("shell", ["bash", "sh", "zsh", "dash", "/bin/bash"])
    def test_shell_dash_c(self, shell: str) -> None:
        assert list(nested_scripts([shell, "-c", "git status"])) == ["git status"]

    def test_shell_without_dash_c_has_no_script(self) -> None:
        assert list(nested_scripts(["bash", "-e"])) == []
        assert list(nested_scripts(["bash", "script.sh"])) == []

    def test_other_commands_have_no_scripts(self) -> None:
        assert list(nested_scripts(["tool", "status"])) == []

    def test_wrapper_prefix_is_scanned(self) -> None:
        assert list(nested_scripts(["env", "FOO=1", "bash", "-c", "x"])) == ["x"]


class TestCommandMatches:
    def test_top_level_match(self) -> None:
        assert command_matches("a && b", _starts_with("b"))

    def test_no_match(self) -> None:
        assert not command_matches("a && b", _starts_with("z"))

    def test_descends_into_bash_c_and_eval(self) -> None:
        predicate = _starts_with("needle")
        assert command_matches("bash -c 'needle'", predicate)
        assert command_matches("eval needle", predicate)

    def test_depth_cap(self) -> None:
        assert MAX_NESTING == 2
        predicate = _starts_with("needle")
        two = "bash -c \"bash -c 'needle'\""
        three = 'bash -c "bash -c \\"bash -c \'needle\'\\""'
        assert command_matches(two, predicate)
        assert not command_matches(three, predicate)

    def test_unterminated_quote_raises(self) -> None:
        with pytest.raises(ValueError, match=r"."):
            command_matches('needle "oops', _starts_with("needle"))

    @pytest.mark.parametrize(
        "command",
        [
            "printf '%s' bash -o pipefail -c \"O'Reilly\"; needle",
            'zsh -coerrexit needle "O\'Reilly"',
            'cat <<EOF\nbash -c "don\'t"\nEOF\nneedle',
            'bash -c "don\'t"\nneedle',
            'bash -c "don\'t"; eval needle',
            'bash -c "bash -c \\"don\'t\\"\nneedle"',
        ],
    )
    def test_unparseable_nested_script_does_not_stop_the_scan(
        self, command: str
    ) -> None:
        assert command_matches(command, _starts_with("needle"))

    def test_unparseable_nested_script_alone_does_not_match(self) -> None:
        assert not command_matches('bash -c "O\'Reilly"', _starts_with("needle"))

    def test_unparseable_nested_script_ends_only_its_segments_nested_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Every ``eval`` word yields a suffix script that fails the same way, so
        # trying each in turn is quadratic.
        parsed: list[str] = []

        def counting(
            command: str,
            *,
            heredoc_bodies: bool = True,
            operators_only: bool = False,
        ) -> list[list[str]]:
            parsed.append(command)
            return line_segments(
                command,
                heredoc_bodies=heredoc_bodies,
                operators_only=operators_only,
            )

        monkeypatch.setattr("cw.cli._shell_scan.line_segments", counting)
        command = "echo " + "eval " * 50 + '"don\'t"\nneedle'
        assert command_matches(command, _starts_with("needle"))
        assert len(parsed) == 2  # the command, then one nested attempt

    def test_only_the_first_eval_is_followed_when_running_only(self) -> None:
        segment = ["eval", "eval", "tool"]

        assert list(nested_scripts(segment)) == ["eval tool", "tool"]
        assert list(nested_scripts(segment, running_only=True)) == ["eval tool"]

    def test_repeated_eval_words_are_scanned_once_per_level(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Following every ``eval`` suffix at every level is cubic in their number.
        parsed: list[str] = []

        def counting(
            command: str,
            *,
            heredoc_bodies: bool = True,
            operators_only: bool = False,
        ) -> list[list[str]]:
            parsed.append(command)
            return line_segments(
                command,
                heredoc_bodies=heredoc_bodies,
                operators_only=operators_only,
            )

        monkeypatch.setattr("cw.cli._shell_scan.line_segments", counting)
        command = "echo " + "eval " * 240 + "needle"

        assert not command_matches(command, _starts_with("absent"), operators_only=True)
        assert len(parsed) == 1 + MAX_NESTING

    def test_candidates_after_a_parse_error_are_never_built(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``basename`` is read once per token a candidate is built from, so the
        # tokens after the first ``eval`` are read only if more are built.
        inspected: list[str] = []

        def recording(token: str) -> str:
            inspected.append(token)
            return basename(token)

        monkeypatch.setattr("cw.cli._shell_scan.basename", recording)
        segment = ["eval"] * 50 + ["don't"]

        assert not any_nested_script(
            segment, lambda script: bool(line_segments(script))
        )
        assert inspected == ["eval"]

    def test_trailing_comment_does_not_hide_the_next_line(self) -> None:
        assert command_matches("git stash # note\necho x", _starts_with("echo"))
        assert command_matches("git stash # note\necho x", _starts_with("git"))
        assert command_matches("a # note\nb", _starts_with("b"))

    @pytest.mark.parametrize("command", ["a $#\nb", "a ${#x}\nb", "a a#b\nb"])
    def test_mid_word_hash_does_not_hide_the_next_line(self, command: str) -> None:
        assert command_matches(command, _starts_with("b"))

    def test_nested_bash_c_sees_line_after_trailing_comment(self) -> None:
        def exact_other(segment: list[str]) -> bool:
            return segment == ["other"]

        assert command_matches('bash -c "needle # c\nother"', exact_other)

    def test_nested_eval_sees_line_after_trailing_comment(self) -> None:
        assert command_matches("eval 'x # c\nneedle'", _starts_with("needle"))

    def test_two_level_nesting_sees_line_after_trailing_comment(self) -> None:
        assert command_matches(
            "bash -c \"bash -c 'x # c\nneedle'\"", _starts_with("needle")
        )

    def test_comment_only_trailing_text_does_not_match(self) -> None:
        assert not command_matches("echo hi # needle", _starts_with("needle"))

    def test_backslash_continuation_joins_words(self) -> None:
        def git_stash(segment: list[str]) -> bool:
            return " ".join(segment) == "git stash"

        assert command_matches("git \\\nstash", git_stash)


class TestHeredocBodiesOptOut:
    """``heredoc_bodies=False`` (#4151): a heredoc body is data, never a command."""

    def test_body_is_excluded_and_following_line_kept(self) -> None:
        assert line_segments("cat <<EOF\nneedle\nEOF\nafter", heredoc_bodies=False) == [
            ["cat", "<<", "EOF"],
            ["after"],
        ]

    def test_default_still_includes_the_body(self) -> None:
        assert ["needle"] in line_segments("cat <<EOF\nneedle\nEOF\nafter")

    def test_flag_reaches_a_bash_c_script(self) -> None:
        command = "bash -c 'cat <<EOF\nneedle\nEOF'"
        assert command_matches(command, _starts_with("needle"))
        assert not command_matches(
            command, _starts_with("needle"), heredoc_bodies=False
        )

    def test_stray_quote_raises_without_bodies_and_parses_by_default(self) -> None:
        command = 'a $[1<<2 ]\necho "x\n2\n"'
        assert line_segments(command)
        with pytest.raises(ValueError, match="No closing quotation"):
            line_segments(command, heredoc_bodies=False)


class TestOperatorsOnly:
    """``operators_only=True``: quoted punctuation is a word, never an operator."""

    @pytest.mark.parametrize(
        ("command", "literal"),
        [
            ("a ';' b", ";"),
            ("a '|' b", "|"),
            ("a '&&' b", "&&"),
            ("a '(' b", "("),
            ("a ')' b", ")"),
            ("a '<' b", "<"),
            ("a '>' b", ">"),
            ("a '\n' b", "\n"),
            ('a ";" b', ";"),
            ('a "\\;" b', "\\;"),
            ("a \\; b", ";"),
            ("a \\| b", "|"),
            ("a \\& b", "&"),
        ],
    )
    def test_quoted_or_escaped_punctuation_stays_an_argument(
        self, command: str, literal: str
    ) -> None:
        assert line_segments(command, operators_only=True) == [["a", literal, "b"]]

    @pytest.mark.parametrize("command", ["a ';' b", "a '|' b", "a \\; b"])
    def test_default_still_splits_on_it(self, command: str) -> None:
        assert line_segments(command) == [["a"], ["b"]]

    def test_unquoted_operators_still_split(self) -> None:
        assert line_segments("a; b | c && (d)\ne", operators_only=True) == [
            ["a"],
            ["b"],
            ["c"],
            ["d"],
            ["e"],
        ]

    def test_quoted_script_keeps_its_text_for_the_nested_scan(self) -> None:
        command = "bash -c 'x; needle'"
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    def test_flag_reaches_a_nested_script(self) -> None:
        command = "bash -c \"x ';' needle\""
        assert command_matches(command, _starts_with("needle"))
        assert not command_matches(command, _starts_with("needle"), operators_only=True)

    def test_flag_reaches_a_heredoc_body(self) -> None:
        command = "cat <<EOF\nx ';' needle\nEOF"
        assert ["needle"] in line_segments(command)
        assert ["needle"] not in line_segments(command, operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            "x=(needle)",
            "x+=(\nneedle\n)",
            "f() { needle; }",
            "f ( )\n{\nneedle\n}",
            "function f {\nneedle\n}",
            "a; then function f {\nneedle\n}",
            "time function f {\nneedle\n}",
            "time -p function f {\nneedle\n}",
            "! function f {\nneedle\n}",
        ],
    )
    def test_array_and_function_syntax_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="not a command"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize(
        "command",
        [
            "x=$(needle)",
            "x=1\n(needle)",
            "(needle)",
            "a && (needle)",
            "a function; needle",
            "a time function; needle",
            "a -p function; needle",
        ],
    )
    def test_substitutions_and_subshells_are_not_refused(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            "a ${x:-b; needle}",
            "a ${x:-b needle}",
            "a ${x:-$(needle)}",
            "a ${x:-'}'; needle}",
            'a "${x:-"; needle; "}"',
        ],
    )
    def test_unclear_parameter_expansion_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="parameter expansion"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize(
        "command",
        ["a ${x}; needle", 'a "${x:?b; c}"; needle', "a '${' ; needle"],
    )
    def test_clear_parameter_expansion_is_not_refused(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            "bash -n -c needle",
            "bash -nvc needle",
            "sh -D -c needle",
            "bash --version -c needle",
        ],
    )
    def test_script_of_a_non_running_shell_is_not_followed(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"))
        assert not command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command", ["bash -lc needle", "bash --norc --noprofile -ec needle"]
    )
    def test_script_of_a_running_shell_is_followed(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    def test_gate_job_command_is_not_followed(self) -> None:
        command = "python3 gate_job.py run --name t --command 'needle'"
        assert command_matches(command, _starts_with("needle"))
        assert not command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("a >f b", [["a", "b"]]),
            (">f a b", [["a", "b"]]),
            ("a 2>&1 b", [["a", "b"]]),
            ("a <<<'x y' b", [["a", "b"]]),
            ("a >'' b", [["a", "b"]]),
            ("(a)>f; b", [["a"], ["b"]]),
            ("a >f\nb", [["a"], ["b"]]),
            ("a '>' f", [["a", ">", "f"]]),
            ("a \\> f", [["a", ">", "f"]]),
        ],
    )
    def test_redirections_are_not_words(
        self, command: str, expected: list[list[str]]
    ) -> None:
        assert line_segments(command, operators_only=True) == expected

    def test_default_keeps_redirections(self) -> None:
        assert line_segments("a >f b") == [["a", ">", "f", "b"]]

    @pytest.mark.parametrize("command", ["a <(b) c", "a >(b) c", "a > >(b) c"])
    def test_process_substitution_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="process substitution"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize("command", ["a $'b' c", 'a $"b" c', "a $\\\n'b' c"])
    def test_dollar_quoting_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="dollar quoting"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize(
        "command", ["needle '$'", 'needle "a$"', "needle \\$'b'", "needle $ 'b'"]
    )
    def test_quoted_or_spaced_dollar_is_not_refused(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            "a $(b) c",
            "a $((1)) c",
            "a $(b)c",
            "a $(b) >f c",
            "a >$(b) c",
            "a $(b <<EOF\nx\nEOF\n) c",
            "a `b; c` d",
            "a >`b; c` d",
        ],
    )
    def test_words_after_a_substitution_are_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="split from their command"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize(
        "command",
        [
            "a $(b); needle",
            "a $(b)\nneedle",
            "a $(b) >f && needle",
            "(a) && needle",
            "x=$(needle)",
            "a `b` c; needle",
            "a `b; c`; needle",
            "a '`' b; needle",
        ],
    )
    def test_substitution_that_ends_its_command_is_not_refused(
        self, command: str
    ) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        ["a @(b|c)", "a ?(b)", "a *(b)", "a +(b)", "a !(b)", "a @\\\n(b)"],
    )
    def test_extended_glob_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="extended glob"):
            line_segments(command, operators_only=True)
        assert line_segments(command)

    @pytest.mark.parametrize(
        "command", ["! (needle)", "a '@(' ; needle", "a *.py; needle"]
    )
    def test_non_glob_punctuation_is_not_refused(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            'a "`b "c|d"`"',
            'a "$(b "$(c "d|e")")"',
            'a "$(b "`c`")"',
            'a "$(b "c)',
            'a "$(b "$\\\n(c \'x)y|d\')")"',
            'a "$(b # )\n)"',
            'a "$(case x in y) b;; esac)"',
            'a "$(b <<EOF\nc\nEOF\n)"',
            'a "$(b ${c#)})"',
            "a \"$(b $'c')\"",
            'a "$(`b`)"',
            'a "$(b \\\n)"',
            "a \"$(cat <<'EOF'\nc\n)\"",
            "a \"$(cat <<'EOF'\nc\nEOF\nd)\"",
            'a "$(cat <<EOF\nc \\\nEOF\n)"',
            'a "$(cat <<\\EOF\nc\nEOF\n)"',
            'a "$(b"',
            'a "`b"',
        ],
    )
    def test_unclear_quoted_substitution_is_refused(self, command: str) -> None:
        with pytest.raises(ValueError, match="quoted substitution"):
            line_segments(command, operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            'a "$(b)"; needle',
            "a \"$(b ')' | (c))\"; needle",
            'a "$((1 + 2))" "${x}"; needle',
            'a "$(b <<<c ${d} e#f)"; needle',
            'a "`b \\"c\\"`"; needle',
            'a "$(b)$(c)`d`"; needle',
            'a "\\$(b)" \'$("c")\'; needle',
        ],
    )
    def test_clear_quoted_substitution_is_not_refused(self, command: str) -> None:
        assert command_matches(command, _starts_with("needle"), operators_only=True)

    @pytest.mark.parametrize(
        "command",
        [
            'a "$(b "c|d")" e',
            'a "$(b "-C;x" "$y" "${z}" "w$" "\\"")" e',
            'a "$(b \'"\' c)" e',
            'a "$(b \'x)\' "(y) | z")" e',
            'a "$(b "c d" | (f))" e',
        ],
    )
    def test_requoting_substitution_stands_as_one_word(self, command: str) -> None:
        assert line_segments(command, operators_only=True) == [["a", "_", "e"]]

    @pytest.mark.parametrize(
        "command",
        [
            'a "$(cat <<\'EOF\'\nsay "x; b" y\nEOF\n)" c',
            'a "$(cat <<-"EOF"\n\tsay "x; b" y\n\tEOF\n)" c',
            'a "$(cat <<EOF\nsay "x; b" y\nEOF\n)" c',
        ],
    )
    def test_cat_heredoc_is_data(self, command: str) -> None:
        assert line_segments(command, operators_only=True) == [["a", "_", "c"]]
        # The default scan is unchanged: the body's quotes still split it.
        assert len(line_segments(command)) == 2


class TestWithoutRedirects:
    """#4062: the redirect stripper is the shared scanner's `without_redirects`."""

    def test_drops_file_and_fd_redirects_with_their_operands(self) -> None:
        from cw.cli._shell_scan import line_segments, without_redirects

        assert without_redirects(["pkill", "x", ">", "/dev/null"]) == ["pkill", "x"]
        assert without_redirects(line_segments("pkill x 2>&1")[0]) == ["pkill", "x"]

    def test_keeps_a_bare_number_before_the_operator_as_an_argument(self) -> None:
        from cw.cli._shell_scan import without_redirects

        # The scanner drops an fd number that touches its operator, so a number
        # that survives before one is an argument (``pkill 2 >& 1``).
        assert without_redirects(["pkill", "2", ">&", "1"]) == ["pkill", "2"]

    def test_keeps_plain_tokens(self) -> None:
        from cw.cli._shell_scan import without_redirects

        assert without_redirects(["cat", "plain", "token"]) == ["cat", "plain", "token"]


class TestGateJobRecogniser:
    """#4267: a gate job's ``--command`` is a script ``gate_slot`` runs."""

    @pytest.mark.parametrize(
        "token",
        ["gate_job.py", "/x/.claude/scripts/gate_job.py", "$GATE_JOB", "${GATE_JOB}"],
    )
    def test_gate_job_tokens(self, token: str) -> None:
        assert is_gate_job_token(token)

    @pytest.mark.parametrize("token", ["gate_job", "gate_slot.py", "$GATE", "GATE_JOB"])
    def test_other_tokens(self, token: str) -> None:
        assert not is_gate_job_token(token)

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["run", "--command", "make"], "make"),
            (["run", "--command=make test"], "make test"),
            (["run", "--name", "x"], None),
            (["run", "--command"], None),
        ],
    )
    def test_gate_job_command(self, args: list[str], expected: str | None) -> None:
        assert gate_job_command(args) == expected

    @pytest.mark.parametrize(
        "args",
        [
            ["--command", "echo ok", "--command", "git stash"],
            ["--command=echo ok", "--command=git stash"],
            ["--command", "echo ok", "--command=git stash"],
            ["--command=echo ok", "--command", "git stash"],
        ],
    )
    def test_the_last_command_wins_as_it_does_in_the_runner(
        self, args: list[str]
    ) -> None:
        segment = ["python3", "gate_job.py", "run", "--name", "a", *args]

        assert gate_job_command(args) == "git stash"
        assert list(nested_scripts(segment)) == ["git stash"]

    @pytest.mark.parametrize(
        ("segment", "expected"),
        [
            (["python3", "/x/gate_job.py", "run", "--job", "a"], ["--job", "a"]),
            (["python3.12", "gate_job.py", "run"], []),
            (["python", "$GATE_JOB", "run", "--job", "a"], ["--job", "a"]),
            (["${GATE_JOB}", "run", "--job", "a"], ["--job", "a"]),
            (["python3", "/x/gate_job.py", "--help"], None),
            (["python3", "/x/gate_job.py"], None),
            (["python3", "other.py", "run"], None),
            (["env", "python3", "gate_job.py", "run"], None),
            ([], None),
        ],
    )
    def test_gate_job_run_args(
        self, segment: list[str], expected: list[str] | None
    ) -> None:
        assert gate_job_run_args(segment) == expected

    def test_nested_scripts_yields_the_command_value(self) -> None:
        segment = ["python3", "gate_job.py", "run", "--command", "git stash"]

        assert list(nested_scripts(segment)) == ["git stash"]

    def test_nested_scripts_skips_a_gate_job_without_command(self) -> None:
        assert list(nested_scripts(["gate_job.py", "run", "--job", "a"])) == []

    def test_command_matches_sees_inside_a_gate_job_command(self) -> None:
        assert command_matches(
            "python3 gate_job.py run --name t --command 'make; needle x'",
            _starts_with("needle"),
        )
