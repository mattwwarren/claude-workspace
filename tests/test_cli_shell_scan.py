"""Tests for ``cw.cli._shell_scan``, the quote-aware shell scanner (#1418).

Extracted from ``cw.cli.guard_hook_install`` (#3076) when ``cw guard-git-stash``
became the second guard to need it. ``tests/test_cli_guard_hook_install.py``
stays the end-to-end regression net for the extraction; these are the direct
tests of the helpers.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from cw.cli._shell_scan import (
    MAX_NESTING,
    basename,
    command_matches,
    dash_c_scripts,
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
        assert nested_scripts(["eval", "tool", "status"]) == ["tool status"]

    @pytest.mark.parametrize("shell", ["bash", "sh", "zsh", "dash", "/bin/bash"])
    def test_shell_dash_c(self, shell: str) -> None:
        assert nested_scripts([shell, "-c", "git status"]) == ["git status"]

    def test_shell_without_dash_c_has_no_script(self) -> None:
        assert nested_scripts(["bash", "-e"]) == []
        assert nested_scripts(["bash", "script.sh"]) == []

    def test_other_commands_have_no_scripts(self) -> None:
        assert nested_scripts(["tool", "status"]) == []

    def test_wrapper_prefix_is_scanned(self) -> None:
        assert nested_scripts(["env", "FOO=1", "bash", "-c", "x"]) == ["x"]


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
        ],
    )
    def test_unparseable_nested_script_does_not_stop_the_scan(
        self, command: str
    ) -> None:
        assert command_matches(command, _starts_with("needle"))

    def test_unparseable_nested_script_alone_does_not_match(self) -> None:
        assert not command_matches('bash -c "O\'Reilly"', _starts_with("needle"))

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


class TestWithoutRedirects:
    """#4062: the redirect stripper is the shared scanner's `without_redirects`."""

    def test_drops_file_and_fd_redirects_with_their_operands(self) -> None:
        from cw.cli._shell_scan import line_segments, without_redirects

        assert without_redirects(["pkill", "x", ">", "/dev/null"]) == ["pkill", "x"]
        assert without_redirects(line_segments("pkill x 2>&1")[0]) == ["pkill", "x"]

    def test_pops_a_bare_fd_number_before_the_operator(self) -> None:
        from cw.cli._shell_scan import without_redirects

        assert without_redirects(["pkill", "2", ">&", "1"]) == ["pkill"]

    def test_keeps_plain_tokens(self) -> None:
        from cw.cli._shell_scan import without_redirects

        assert without_redirects(["cat", "plain", "token"]) == ["cat", "plain", "token"]
