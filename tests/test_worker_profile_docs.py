"""Doc conformance for ``worker_profile`` (RFC 0022 P1, #4104).

Pins the operator-facing strings: the CONFIG_REFERENCE Client Fields row, the
``lanes`` row, the ``### Worker profile`` section, the P3 (#4106) sentences
elsewhere in CONFIG_REFERENCE and INSTALL, and the changelog entries.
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
    "narrows its skill listing and plugins",
    # RFC 0022 P3 (#4106): what a profiled spawn does.
    "loads only the resolved MCP servers and no output style",
    "`--strict-mcp-config`",
    "where `<plugin>` is the plugin id without its `@<marketplace>` suffix",
    "A `true` in a `settings.local.json` adds nothing",
    "a plugin that neither file names stays out",
    "A name with no usable definition is left out and reported once per spawn, "
    "with the reason",
    "profile not applied: tickets unresolved",
    "is unset or is not `github-issues`",
    "MCP and output style stay at their unprofiled defaults",
    "A profiled spawn never fails or parks because of the profile",
    "A branch's own `.claude/settings.json` cannot approve a server",
    "claude.ai connectors",
    "`worker-profile/<client>/client.mcp.json`",
    "`worker-profile/<client>/lane.<lane>.mcp.json`",
    "with mode 0600 in a 0700 directory",
    "The file stays behind when a client opts out",
)

_INSTALL = _ROOT / "docs" / "INSTALL.md"

#: (file, needle) pins outside the ``### Worker profile`` section (#4106).
_STATES: tuple[tuple[Path, str], ...] = (
    (_CONFIG, "A plugin that forces its own output style still applies it"),
    (
        _CONFIG,
        "the clause also names each unresolved server or plugin, or says "
        "`profile not applied` with the cause",
    ),
    (
        _INSTALL,
        "it also lists each unresolved server or plugin, or says "
        "`profile not applied` with the cause",
    ),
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


@pytest.mark.parametrize(("path", "needle"), _STATES)
def test_config_reference_states(path: Path, needle: str) -> None:
    assert _norm(needle) in _norm(path.read_text(encoding="utf-8"))


def test_p3_changelog_entry() -> None:
    entry = changelog_entry("(#4106, RFC 0022 P3)")
    assert "worker profile" in entry
    assert "(#4104)" not in entry
    assert "(#4105" not in entry
