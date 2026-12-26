"""Tests for cw.cli.up: the ``cw up`` command line (#4358)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner
from cw.cli.up import up

from cw.cli import main
from cw.cli.dev_queue.run import dev_queue_serve
from cw.dispatch_supervisor import ServeOptions
from cw.exceptions import CwError, DispatchServeError

_SERVE_ONLY = {"force", "supervised"}
_USAGE_ERROR = 2


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[ServeOptions]:
    """Replace ``run_up``; returns the options of each call."""
    seen: list[ServeOptions] = []
    monkeypatch.setattr("cw.cli.up.run_up", seen.append)
    return seen


def test_up_defaults_forward_serve_defaults(calls: list[ServeOptions]) -> None:
    result = CliRunner().invoke(main, ["up"])
    assert result.exit_code == 0, result.output
    assert calls == [
        ServeOptions(
            max_parallel=None,
            use_plan=False,
            parent=None,
            quiet=False,
            auto_ff=True,
            client=None,
            max_restarts=-1,
        )
    ]


def test_up_supplied_options_forwarded(
    monkeypatch: pytest.MonkeyPatch, calls: list[ServeOptions]
) -> None:
    looked_up: list[str] = []
    monkeypatch.setattr("cw.cli.up.get_client", looked_up.append)
    argv = ["up", "-p", "3", "--use-plan", "--parent", "s1", "--quiet"]
    argv += ["--no-auto-ff", "-c", "acme", "--max-restarts", "2"]
    result = CliRunner().invoke(main, argv)
    assert result.exit_code == 0, result.output
    assert calls == [
        ServeOptions(
            max_parallel=3,
            use_plan=True,
            parent="s1",
            quiet=True,
            auto_ff=False,
            client="acme",
            max_restarts=2,
        )
    ]
    assert looked_up == ["acme"]


def test_up_auto_ff_flag(calls: list[ServeOptions]) -> None:
    result = CliRunner().invoke(main, ["up", "--auto-ff"])
    assert result.exit_code == 0, result.output
    assert calls[0].auto_ff is True


def test_up_options_mirror_dev_queue_serve() -> None:
    """The option block is a copy; this fails when either side drifts."""
    serve = [p.to_info_dict() for p in dev_queue_serve.params]
    expected = [info for info in serve if info["name"] not in _SERVE_ONLY]
    assert len(expected) == len(serve) - len(_SERVE_ONLY)
    assert [p.to_info_dict() for p in up.params] == expected


def test_up_has_no_channel_options(calls: list[ServeOptions]) -> None:
    names = {param.name for param in up.params}
    assert names.isdisjoint({"port", "host", "allow_unsigned"})
    result = CliRunner().invoke(main, ["up", "--port", "9000"])
    assert result.exit_code == _USAGE_ERROR
    assert "No such option" in result.output
    assert "--port" in result.output
    assert calls == []


@pytest.mark.parametrize("flag", ["--force", "--supervised"])
def test_up_rejects_force_and_supervised(calls: list[ServeOptions], flag: str) -> None:
    result = CliRunner().invoke(main, ["up", flag])
    assert result.exit_code == _USAGE_ERROR
    assert "No such option" in result.output
    assert flag in result.output
    assert calls == []


def test_up_validates_client(
    monkeypatch: pytest.MonkeyPatch, calls: list[ServeOptions]
) -> None:
    def _unknown(name: str) -> object:
        msg = f"unknown client {name}"
        raise CwError(msg)

    monkeypatch.setattr("cw.cli.up.get_client", _unknown)
    result = CliRunner().invoke(main, ["up", "-c", "nope"])
    assert result.exit_code == 1
    assert "unknown client nope" in result.output
    assert calls == []


def test_up_converts_dispatch_serve_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(_options: ServeOptions) -> None:
        msg = "dispatch loop already running (pid 4242) — stop it first"
        raise DispatchServeError(msg)

    monkeypatch.setattr("cw.cli.up.run_up", _refuse)
    result = CliRunner().invoke(main, ["up"])
    assert result.exit_code == 1
    assert "Error: dispatch loop already running (pid 4242)" in result.output
