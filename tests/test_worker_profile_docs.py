"""Doc conformance for ``worker_profile`` (RFC 0022 P1, #4104).

Pins the operator-facing strings: the CONFIG_REFERENCE Client Fields row, the
``lanes`` row, the ``### Worker profile`` section, and the changelog entry.
Needles are matched after :func:`_norm`, so line wrapping does not matter.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._shared.workflow_text import _norm, _section_between, changelog_entry

_ROOT = Path(__file__).resolve().parent.parent
_CONFIG = _ROOT / "config" / "CONFIG_REFERENCE.md"

_SECTION_NEEDLES = (
    "replaces the client's block wholesale",
    "`extra_mcp_servers`",
    "`extra_plugins`",
    "`{}` opts in with no extras",
    "A `worker_profile` block on a lane under a client with no `worker_profile` "
    "opts that lane in",
    "A client and lane that write no `worker_profile` block behave exactly as today",
    "Config load checks structure only",
    "does not check that a server is declared",
    "a ceiling, never a grant",
    "codex turns keep their MCP disablement",
    'An older cw rejects the `worker_profile` key (`extra="forbid"`)',
    "`cw lane set` is unchanged",
    "unrelated to",
    "Codex Lean Reviewer Profile",
    "`--profile`",
    "`cw lane ls` iterates `client.effective_lanes`, which synthesizes",
    "adds the first spawn-path reader",
)


def _row(text: str, field: str) -> str:
    prefix = f"| `{field}` |"
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    assert lines, f"no table row for `{field}`"
    return lines[0]


def _config() -> str:
    return _CONFIG.read_text(encoding="utf-8")


def test_client_fields_row() -> None:
    row = _row(_config(), "worker_profile")
    assert "WorkerProfile" in row
    assert "opt-in" in row
    assert "[Worker profile](#worker-profile)" in row


def test_lanes_row_names_the_lane_field() -> None:
    assert "worker_profile: WorkerProfile | null = null" in _row(_config(), "lanes")


@pytest.mark.parametrize("needle", _SECTION_NEEDLES)
def test_section_states(needle: str) -> None:
    section = _norm(_section_between(_config(), "### Worker profile", "\n### "))
    assert _norm(needle) in section


def test_changelog_entry() -> None:
    assert "worker_profile" in changelog_entry("(#4104)")
