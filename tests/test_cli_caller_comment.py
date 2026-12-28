"""The two CLI pieces behind "cw prints a comment, the caller posts it" (#4605)."""

from __future__ import annotations

import click
import pytest
from click.testing import CliRunner

from cw.cli._caller_comment import echo_comment_for_caller, removed_option
from cw.gh import AGENT_COMMENT_MARKER

_REMOVED = "--gone was removed: this command prints the text instead."


@click.command()
@removed_option("--gone", _REMOVED)
@click.option("--kept", is_flag=True, help="A flag that stays.")
def _command(kept: bool) -> None:
    """Print whether the body ran."""
    click.echo(f"ran kept={kept}")


def test_echo_prints_the_heading_then_the_marked_body(
    capsys: pytest.CaptureFixture[str],
) -> None:
    echo_comment_for_caller("line one\nline two", heading="Post this:")

    captured = capsys.readouterr()
    assert captured.out == (
        f"\nPost this:\nline one\nline two\n\n{AGENT_COMMENT_MARKER}\n"
    )
    assert captured.err == ""


def test_removed_option_is_a_usage_error_before_the_command_runs() -> None:
    result = CliRunner().invoke(_command, ["--gone"])

    assert result.exit_code == click.UsageError.exit_code
    assert _REMOVED in result.stderr
    assert "ran" not in result.stdout


def test_removed_option_is_reported_before_a_missing_required_option() -> None:
    """Eager: an old command line learns about the flag, not about ``--file``."""

    @click.command()
    @click.option("--file", "file_", required=True)
    @removed_option("--gone", _REMOVED)
    def _needs_file(file_: str) -> None:
        click.echo(file_)

    result = CliRunner().invoke(_needs_file, ["--gone"])

    assert _REMOVED in result.stderr
    assert "--file" not in result.stderr


def test_removed_option_is_absent_from_help_and_from_the_callback() -> None:
    runner = CliRunner()

    helped = runner.invoke(_command, ["--help"])
    plain = runner.invoke(_command, ["--kept"])

    assert "--gone" not in helped.output
    assert "--kept" in helped.output
    assert plain.output == "ran kept=True\n"
