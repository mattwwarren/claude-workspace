"""Tests for ``scripts/shell_scan.py``, the quote-aware shell scanner (#1418).

``scripts/inventory_cw_usage.py`` is its one consumer. It lived in ``cw.cli``
until the worker guard hooks that shared it were removed (#4596).
"""

from __future__ import annotations

import pytest
from scripts import shell_scan
from scripts.shell_scan import (
    MAX_NESTING,
    basename,
    dash_c_scripts,
    gate_job_command,
    is_gate_job_token,
    line_segments,
    nested_scripts,
    without_redirects,
)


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
        real = shell_scan._read_word
        calls: list[int] = []

        def counting(command: str, start: int) -> tuple[str, bool, int] | None:
            calls.append(start)
            return real(command, start)

        monkeypatch.setattr(shell_scan, "_read_word", counting)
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

    def test_an_unparseable_reading_does_not_hide_the_other(self) -> None:
        """#4062: the bash reading of the cluster is ``O'Reilly``, zsh's is not."""
        assert list(nested_scripts(["zsh", "-coerrexit", "cw status", "O'Reilly"])) == [
            "cw status"
        ]

    def test_the_depth_bound_consumers_apply(self) -> None:
        assert MAX_NESTING == 2


class TestWithoutRedirects:
    """#4062: the redirect stripper is the shared scanner's `without_redirects`."""

    def test_drops_file_and_fd_redirects_with_their_operands(self) -> None:
        assert without_redirects(["pkill", "x", ">", "/dev/null"]) == ["pkill", "x"]
        assert without_redirects(line_segments("pkill x 2>&1")[0]) == ["pkill", "x"]

    def test_keeps_a_bare_number_before_the_operator_as_an_argument(self) -> None:
        # The scanner drops an fd number that touches its operator, so a number
        # that survives before one is an argument (``pkill 2 >& 1``).
        assert without_redirects(["pkill", "2", ">&", "1"]) == ["pkill", "2"]

    def test_keeps_plain_tokens(self) -> None:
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

    def test_nested_scripts_yields_the_command_value(self) -> None:
        segment = ["python3", "gate_job.py", "run", "--command", "git stash"]

        assert list(nested_scripts(segment)) == ["git stash"]

    def test_nested_scripts_skips_a_gate_job_without_command(self) -> None:
        assert list(nested_scripts(["gate_job.py", "run", "--job", "a"])) == []
