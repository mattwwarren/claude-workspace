"""Guard tests: docs and skills describe the per-session cw-operator wiring (#3170).

Pure-markdown assertions in the style of
``tests/test_orchestration_skill_discipline.py``: ``cw orchestrator-start``
subscribes its session to ``cw-operator`` through a per-session
``--mcp-config`` file, and the watch Monitor stays the fallback for sessions
started any other way.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from cw.orchestrator_session import ORCHESTRATOR_CHANNEL, ORCHESTRATOR_MCP_SERVER
from tests._shared.workflow_text import _norm, yaml_fence_containing

ROOT = Path(__file__).parent.parent
SKILLS = ROOT / ".claude" / "skills"
OPERATOR_DOC = ROOT / "docs" / "operator-channel.md"
ORCHESTRATOR_AGENT = ROOT / ".claude" / "agents" / "cw-orchestrator.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _between(content: str, start: str, end: str) -> str:
    """Normalized text of *content* from *start* up to *end*."""
    begin = content.index(start)
    return _norm(content[begin : content.index(end, begin)])


def test_operator_channel_doc_documents_per_session_mcp_config() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "Per-session subscription (orchestrator)" in doc
    assert "--mcp-config" in doc
    assert "cw orchestrator-start" in doc
    assert "server:cw-operator" in doc
    assert "all-sessions alternative" in doc


def test_operator_channel_doc_no_longer_defers_skill_adoption() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "Skill/runbook adoption of this channel is deferred" not in doc


def test_cw_orchestration_watching_names_orchestrator_start_keeps_monitor() -> None:
    content = _read(SKILLS / "cw-orchestration" / "SKILL.md")
    watching = _between(content, "- **Watching.**", "- **Posting tracker comments.**")
    assert "cw orchestrator-start" in watching
    assert "cw-operator" in watching
    assert "timeout_ms: 1800000" in watching
    assert "re-arm only when it expires" in watching


def test_orchestrate_sprint_phase4_mentions_orchestrator_start() -> None:
    content = _read(SKILLS / "orchestrate-sprint" / "SKILL.md")
    phase4 = _between(content, "### Phase 4", "### Phase 5")
    assert "cw orchestrator-start" in phase4
    assert '<channel source="cw-operator">' in phase4
    assert "timeout_ms: 1800000" in phase4
    assert "re-arm only when it expires" in phase4


def test_operator_channel_doc_documents_default_attach_and_detach() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "--detach" in doc
    assert "claude attach" in doc


def test_cw_orchestration_watching_mentions_detach_and_attach() -> None:
    content = _read(SKILLS / "cw-orchestration" / "SKILL.md")
    watching = _between(content, "- **Watching.**", "- **Posting tracker comments.**")
    assert "--detach" in watching
    assert "claude attach" in watching


def test_orchestrate_sprint_phase4_mentions_detach_and_attach() -> None:
    content = _read(SKILLS / "orchestrate-sprint" / "SKILL.md")
    phase4 = _between(content, "### Phase 4", "### Phase 5")
    assert "--detach" in phase4
    assert "claude attach" in phase4


def test_operator_channel_doc_default_block_matches_code_default() -> None:
    """The doc's ``operator_channel_forward`` yaml block is the code default (#3976)."""
    from cw.models import OperatorChannelForward

    parsed = yaml_fence_containing(_read(OPERATOR_DOC), "operator_channel_forward")
    documented = parsed["operator_channel_forward"]
    default = OperatorChannelForward()
    assert set(documented["event_types"]) == {t.value for t in default.event_types}
    assert set(documented["task_transition_statuses"]) == {
        s.value for s in default.task_transition_statuses
    }
    assert documented["liveness_min_bucket"] == default.liveness_min_bucket.value


def test_operator_channel_doc_names_stuck_push_and_next_command() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "task.pending_stuck" in doc
    assert "next_command" in doc
    assert "Parity with `cw orchestrate watch`" in doc


def test_orchestrator_agent_handles_the_subscription_notices() -> None:
    notices = _between(
        _read(ORCHESTRATOR_AGENT), "## Link notices", "## Other event types"
    )
    for name in (
        "subscription_unsupported",
        "subscription_rejected",
        "subscription_empty",
    ):
        assert f"`{name}`" in notices
    assert "nothing is arriving" in notices
    assert "cw dev-queue tasks -c <client>" in notices


def test_operator_channel_doc_documents_subscriptions() -> None:
    """#3979: the four tools, presence, peer_marks, and the unauthenticated routes."""
    doc = _norm(_read(OPERATOR_DOC))
    for tool in ("`subscribe(", "`status()`", "`mark(", "`unmark("):
        assert tool in doc
    assert "/operator/presence" in doc
    assert "peer_marks" in doc
    assert "carry no authentication and are for loopback use" in doc
    assert "### `--client-id` scoping" not in doc
    assert "three `cw-operator` routes" not in doc


_ATTACH_HEADING = "Attaching one session by hand"
_DEV_CHANNELS_FLAG = "--dangerously-load-development-channels"


def _attach_section() -> str:
    """The doc's "Attaching one session by hand" section, raw (fences intact)."""
    doc = _read(OPERATOR_DOC)
    match = re.search(rf"^#+ {_ATTACH_HEADING}.*$", doc, flags=re.MULTILINE)
    assert match is not None, f"{_ATTACH_HEADING!r} heading missing"
    rest = doc[match.end() :]
    following = re.search(r"^#{1,3} ", rest, flags=re.MULTILINE)
    return rest[: following.start()] if following else rest


def test_operator_channel_doc_documents_attaching_one_session_by_hand() -> None:
    section = _attach_section()
    inline = re.search(r"--mcp-config '(\{.*?\})'", section)
    assert inline is not None, "inline --mcp-config JSON missing"
    config = json.loads(inline.group(1))
    assert list(config["mcpServers"]) == [ORCHESTRATOR_MCP_SERVER]
    server = config["mcpServers"][ORCHESTRATOR_MCP_SERVER]
    assert server["command"] == "cw"
    assert server["args"] == ["operator-channel", "proxy"]
    assert f"{_DEV_CHANNELS_FLAG}={ORCHESTRATOR_CHANNEL}" in section
    assert "--client-id" in section


def test_operator_channel_doc_uses_the_single_token_channel_flag() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert f"{_DEV_CHANNELS_FLAG}={ORCHESTRATOR_CHANNEL}" in doc
    assert f"{_DEV_CHANNELS_FLAG} {ORCHESTRATOR_CHANNEL}" not in doc


def test_operator_channel_doc_has_no_cw_resume_or_session_done_command() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "cw resume" not in doc
    assert "cw session done" not in doc


def test_operator_channel_doc_pins_the_idle_stop_limit() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    for needle in ("about an hour", "Ctrl+T", "claude agents", "#4309"):
        assert needle in doc, needle
    assert "adds no keep-alive" in doc


def test_operator_channel_doc_pins_the_restart_limit() -> None:
    """A stopped and restarted orchestrator is not a way to get pushes back."""
    doc = _norm(_read(OPERATOR_DOC))
    assert "does not keep the" in doc
    assert "start a new one with `cw orchestrator-start`" in doc
    assert "respawn restores" not in doc
    assert "attach restores" not in doc


def test_operator_channel_doc_states_the_tool_surface_disclosure() -> None:
    doc = _norm(_read(OPERATOR_DOC))
    assert "your full tool surface" in doc
    assert "`disallowed_mcp_tools` still applies" in doc
    assert "`cw orchestrator-start` writes no hook or context files" in doc


def test_operator_channel_doc_says_delivery_is_unconfirmed_and_how_to_check() -> None:
    """#4031: the background launch must not read as one that delivers pushes."""
    doc = _norm(_read(OPERATOR_DOC))
    for needle in (
        "**Delivery is unconfirmed.**",
        "known to receive pushes",
        "`Channel notifications skipped`",
    ):
        assert needle in doc, needle


def test_skills_and_agent_say_delivery_is_unconfirmed() -> None:
    watching = _between(
        _read(SKILLS / "cw-orchestration" / "SKILL.md"),
        "- **Watching.**",
        "- **Posting tracker comments.**",
    )
    phase4 = _between(
        _read(SKILLS / "orchestrate-sprint" / "SKILL.md"), "### Phase 4", "### Phase 5"
    )
    # Skills carry no new ticket refs (test_shipped_doc_ticket_refs_guard).
    for name, text in (("watching", watching), ("phase4", phase4)):
        assert "push delivery in that mode is unconfirmed" in text, name
    assert "delivery is unconfirmed (#4031)" in _norm(_read(ORCHESTRATOR_AGENT))


def test_cw_orchestration_watching_includes_the_by_hand_attach() -> None:
    content = _read(SKILLS / "cw-orchestration" / "SKILL.md")
    watching = _between(content, "- **Watching.**", "- **Posting tracker comments.**")
    assert "claude --mcp-config" in watching
    assert f"{_DEV_CHANNELS_FLAG}={ORCHESTRATOR_CHANNEL}" in watching
    assert "operator-channel" in watching


def test_orchestrate_sprint_phase4_points_to_the_by_hand_attach() -> None:
    content = _read(SKILLS / "orchestrate-sprint" / "SKILL.md")
    phase4 = _between(content, "### Phase 4", "### Phase 5")
    assert "/cw-orchestration" in phase4
    assert "attach" in phase4
