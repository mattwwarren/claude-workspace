"""Doc-structure guards for #4265: worker-run prose must not invoke a bare
``python``.

A dispatched host can carry ``python3`` and no ``python`` on ``PATH``. The review
round id was minted with ``python -c`` in two places, so the id came out empty
and ``cw review workspace init`` refused it. The behaviour test runs both
snippets on a ``python3``-only ``PATH``; the lint keeps any bare ``python``
out of command, skill and agent markdown. Python docstrings are not scanned.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._shared.step25_gates import link_real_python3
from tests._shared.workflow_text import _cmd, _prose_files

_ROUND_ID_ASSIGN = re.compile(r'ROUND_ID="\$\([^`\n]*?\)"')
_BARE_PYTHON = re.compile(
    r"""(?<![\w./-])(?<!uv run )python[ \t]+(?:-|<<|["']?(?:\$|[\w./~<>-]+\.py\b))"""
)
_ROUND_ID_SITES = 2
_HEX_ID = re.compile(r"[0-9a-f]{32}")


def test_round_id_snippets_mint_an_id_on_a_python3_only_path(tmp_path: Path) -> None:
    snippets = _ROUND_ID_ASSIGN.findall(_cmd("auto-dev-review.md"))
    assert len(snippets) == _ROUND_ID_SITES

    bash = shutil.which("bash")
    assert bash is not None
    bin_dir = link_real_python3(tmp_path / "bin")
    for snippet in snippets:
        result = subprocess.run(
            [bash, "-c", f'{snippet}; printf %s "$ROUND_ID"'],
            env={"PATH": str(bin_dir)},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert _HEX_ID.fullmatch(result.stdout), result.stderr


def test_prose_is_scanned_and_has_no_bare_python() -> None:
    files = _prose_files()
    assert files, "no command, skill or agent markdown found to scan"

    hits: list[str] = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _BARE_PYTHON.search(line):
                hits.append(f"{path.name}:{number}: {line.strip()}")
    assert hits == [], "bare `python` invocation in worker prose:\n" + "\n".join(hits)


@pytest.mark.parametrize(
    "line",
    [
        "ROUND_ID=\"$(python -c 'x')\"",
        "python -m x",
        "python scripts/x.py",
        'python "$RESOLVED"',
        'python "scripts/x.py"',
        'python "<tool-dir>/x.py"',
    ],
)
def test_lint_flags_bare_python_invocations(line: str) -> None:
    assert _BARE_PYTHON.search(line)


@pytest.mark.parametrize(
    "line",
    [
        "uv run python -c 'x'",
        "python3 -c 'x'",
        '"<tool-dir>/claude-workspace/bin/python" "$HOME/x.py"',
        "python OR frontend",
        "uv python install 3.13",
    ],
)
def test_lint_ignores_non_bare_python_text(line: str) -> None:
    assert _BARE_PYTHON.search(line) is None
