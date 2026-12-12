"""Trusted autofix command discovery, parsing and running (#3729).

:func:`cw.autofix_commands.trusted_autofix_commands` reads the commands from a
default-branch tree through ``plan_cycle_gates`` and refuses with a typed
token whenever that tree cannot supply them; the home ``prep_pr_state.py`` is
never consulted. :func:`~cw.autofix_commands.parse_ruff_autofix` admits only
plain ruff ``check``/``format`` argv.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw import autofix_commands
from cw.autofix_commands import (
    REFUSE_NO_AUTOFIX_COMMANDS,
    REFUSE_TRUST_UNAVAILABLE,
    REFUSE_UNSUPPORTED_AUTOFIX_COMMAND,
    AutofixCommand,
    parse_ruff_autofix,
    proof_env,
    run_autofix,
    trusted_autofix_commands,
)
from tests._codex_review_helpers import PrepPrStateStub
from tests._shared.autofix_repo import build_autofix_repo, gate_config_text
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable

_TICKET = "T-1"
_CLIENT = "acme"


def _commands(tree: Path) -> tuple[AutofixCommand, ...] | str:
    return trusted_autofix_commands(tree, ticket_id=_TICKET, client=_CLIENT)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "trust"
    path.mkdir()
    return path


def _stub(tree: Path, state: Path, *gates: dict[str, str]) -> PrepPrStateStub:
    stub = PrepPrStateStub(tree / ".claude" / "scripts", state)
    stub.set(gates=list(gates), ceilings={g["name"]: 10 for g in gates})
    return stub


def _config(tree: Path, autofix: dict[str, str]) -> None:
    path = tree / ".claude" / "project-config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(gate_config_text(autofix), encoding="utf-8")


class TestTrustedCommands:
    def test_the_real_detector_gives_the_ruff_pair_in_detect_order(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        fixture = build_autofix_repo(make_git_repo, "real-detector")
        git_in(fixture.repo, "checkout", "-q", "main")

        assert _commands(fixture.repo) == (
            AutofixCommand("ruff", ("check", "--fix", ".")),
            AutofixCommand("ruff-format", ("format", ".")),
        )

    def test_config_fills_a_gate_that_declares_none(
        self, tree: Path, state: Path
    ) -> None:
        _stub(tree, state, {"name": "fmt", "command": "true"})
        _config(tree, {"fmt": "ruff format src/ tests/"})

        assert _commands(tree) == (AutofixCommand("fmt", ("format", "src/", "tests/")),)

    def test_a_malformed_config_value_yields_no_command(
        self, tree: Path, state: Path
    ) -> None:
        _stub(tree, state, {"name": "fmt", "command": "true"})
        config = tree / ".claude" / "project-config.yaml"
        config.write_text("quality_gates:\n  autofix:\n    fmt: 3\n", encoding="utf-8")

        assert _commands(tree) == REFUSE_NO_AUTOFIX_COMMANDS

    def test_no_autofix_anywhere_is_no_autofix_commands(
        self, tree: Path, state: Path
    ) -> None:
        _stub(tree, state, {"name": "lint", "command": "true"})

        assert _commands(tree) == REFUSE_NO_AUTOFIX_COMMANDS

    def test_the_home_script_is_never_consulted(self, tree: Path, state: Path) -> None:
        home = PrepPrStateStub(Path.home() / ".claude" / "scripts", state)
        home.set(
            gates=[{"name": "fmt", "command": "true", "autofix": "ruff format ."}],
            ceilings={"fmt": 10},
        )

        assert _commands(tree) == REFUSE_TRUST_UNAVAILABLE
        assert home.calls() == []

    def test_a_failing_detector_is_trust_unavailable(
        self, tree: Path, state: Path
    ) -> None:
        stub = _stub(tree, state, {"name": "fmt", "command": "true"})
        stub.set(detect_exit=1)

        assert _commands(tree) == REFUSE_TRUST_UNAVAILABLE

    def test_a_stale_detector_is_trust_unavailable(self, tree: Path) -> None:
        script = tree / ".claude" / "scripts" / "prep_pr_state.py"
        script.parent.mkdir(parents=True)
        script.write_text("print('{}')\n", encoding="utf-8")

        assert _commands(tree) == REFUSE_TRUST_UNAVAILABLE

    def test_a_non_ruff_command_is_unsupported(self, tree: Path, state: Path) -> None:
        _stub(
            tree,
            state,
            {"name": "lint", "command": "true", "autofix": "npm run lint -- --fix"},
        )

        assert _commands(tree) == REFUSE_UNSUPPORTED_AUTOFIX_COMMAND


class TestParse:
    @pytest.mark.parametrize(
        ("command", "argv"),
        [
            ("uv run ruff check --fix .", ("check", "--fix", ".")),
            ("ruff format src/ tests/", ("format", "src/", "tests/")),
            ("ruff check --fix --select=I .", ("check", "--fix", "--select=I", ".")),
        ],
    )
    def test_accepted(self, command: str, argv: tuple[str, ...]) -> None:
        assert parse_ruff_autofix(command) == argv

    @pytest.mark.parametrize(
        "command",
        [
            "npm run lint -- --fix",
            "ruff check --config x.toml .",
            "ruff check --config=x.toml .",
            "ruff check -c x .",
            "ruff check --output-file out .",
            "ruff check -o out .",
            "ruff check --cache-dir /tmp/x .",
            "ruff check . && rm -rf x",
            "ruff check . ; rm -rf x",
            "ruff check . | tee x",
            "ruff format . > out",
            "ruff check `x`",
            "uv run --with evil ruff format .",
            "ruff check $(echo .)",
            "ruff lint .",
            "ruff",
            "uv run",
            "",
            "ruff check 'unterminated",
        ],
    )
    def test_rejected(self, command: str) -> None:
        assert parse_ruff_autofix(command) is None


class TestRunner:
    def test_the_env_scrubs_and_repoints_the_scratch_vars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("TMPDIR", "TMP", "TEMP"):
            monkeypatch.setenv(name, "/worker/.cw/tmp")
        monkeypatch.setenv("GIT_DIR", "/elsewhere")
        monkeypatch.setenv("VIRTUAL_ENV", "/worker/.venv")
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/worker/.venv")
        monkeypatch.setenv("RUFF_CACHE_DIR", "/worker/cache")

        env = proof_env(tmp_path)

        assert {env[name] for name in ("TMPDIR", "TMP", "TEMP")} == {str(tmp_path)}
        assert "GIT_DIR" not in env
        assert "VIRTUAL_ENV" not in env
        assert "UV_PROJECT_ENVIRONMENT" not in env
        assert "RUFF_CACHE_DIR" not in env
        assert env["RUFF_NO_CACHE"] == "true"

    def test_the_exit_code_decides(self, tmp_path: Path) -> None:
        ok = (sys.executable, "-c", "raise SystemExit(0)")
        failed = (sys.executable, "-c", "raise SystemExit(3)")
        env = proof_env(tmp_path)

        assert run_autofix(ok, tmp_path, env) is True
        assert run_autofix(failed, tmp_path, env) is False

    def test_an_unlaunchable_command_is_false(self, tmp_path: Path) -> None:
        missing = (str(tmp_path / "no-such-ruff"), "format", ".")

        assert run_autofix(missing, tmp_path, proof_env(tmp_path)) is False

    def test_no_timeout_and_no_stdin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, Any]] = []
        real = subprocess.run

        def _spy(argv: Any, **kwargs: Any) -> Any:
            seen.append(kwargs)
            return real(argv, **kwargs)

        monkeypatch.setattr(autofix_commands.subprocess, "run", _spy)

        run_autofix((sys.executable, "-c", "pass"), tmp_path, proof_env(tmp_path))

        (kwargs,) = seen
        assert "timeout" not in kwargs
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["cwd"] == tmp_path
