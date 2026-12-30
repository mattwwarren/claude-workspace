"""Structural guard: the ``cw-orchestration`` skill's state-to-command map (#2698).

The skill's ``## State to command`` section tells an orchestrator session which
``cw`` command releases each queue state. Prose drifts from code silently, so
this file pins it to the live sources it restates:

- every ``cw ...`` inline span in the map, the command semantics and the
  hazards block resolves to a real leaf command and real flags in the live
  Click tree (the same walk as ``tests/test_dev_queue_next_commands.py``);
- every state key (a backticked span in an entry's bold prefix) is a member of
  the queue, sentinel, blocker, disposition, PR attention or skip-reason vocabulary;
- the first command the map gives for a common state matches the first
  command ``cw.dev_queue.next_commands`` emits for it (``CASES``);
- the human-kept gates are marked operator-only and spell no release command.

The version pin is advisory: it is checked only for shape and for not being
ahead of ``pyproject.toml``, so a release bump never reddens this file.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

import click
import pytest

import cw.dev_queue as dev_queue_mod
from cw.auto_dev_result import KNOWN_BLOCKER_REASONS, Status
from cw.cli import main
from cw.dev_queue import DRAIN_DISPOSITIONS, HOLD_DISPOSITIONS
from cw.dev_queue.next_commands import LANE_PAUSED_SKIP_CODE, next_commands
from cw.dev_queue.park_guidance import RESOLVE_COMMAND
from cw.models import DispatchSkipReason, QueueItemStatus
from cw.pr_hydrate import PrAttentionState
from tests._shared.cli_preflight import walk_click_tree
from tests._shared.workflow_text import _norm
from tests._shipped_red_helpers import make_red_row
from tests._ticket_view_helpers import ACME, ACME_TICKET, CASES

ROOT = Path(__file__).parent.parent
SKILLS = ROOT / ".claude" / "skills"
SKILL_NAME = "cw-orchestration"

STATE_HEADING = "## State to command"
SEMANTICS_HEADING = "## Command semantics"
HAZARDS_HEADING = "## Known cw hazards"
VERSION_HEADING = "## Version"

WHO_ORCHESTRATOR = "orchestrator"
WHO_OPERATOR = "operator only"
SCOPE_HINT_LARGE = "scope_hint: large"
CATCH_ALL_PREFIX = "any other state"
SHOW_COMMAND = "cw dev-queue show <T> -c <C>"
TICKET_PLACEHOLDER = "<T>"
CLIENT_PLACEHOLDER = "<C>"
HELP_FLAG = "--help"
RELEASE_VERBS = ("cw dev-queue requeue", "cw dev-queue approve")
PR_HOLD_KEYS = ("ci_failing", "merge_blocked", "merge_gate_blocked")
RECOVER_RED_COMMAND = "cw dev-queue recover-red-pr <T> -c <C>"
FROM_COMPLETED_COMMAND = "cw dev-queue requeue <T> -c <C> --from-completed"
REGRESS_COMMAND = "cw dev-queue requeue <T> -c <C> --stage impl --regress"
REGRESS_FEEDBACK_COMMAND = REGRESS_COMMAND + " --review-feedback-file <file>"
WAIT_COMMAND = "cw dev-queue wait <T> -c <C>"
NEVER_PAST = "Never approve or finalize past a red or conflicted head"
RETIRED_HOLD = "do not approve, finalize, merge, or manually requeue"
OPERATOR_ONLY_KEYS = (
    "awaiting_operator_signoff",
    "finalize_gate_held",
    "stage_stop_held",
    "scope_hint: large",
)
CATCH_ALL_STATES = (
    "scope_exceeded",
    "forbidden_area",
    "plan_unreviewable",
    "plan_unsound",
    "agent_block",
    "tool_denied",
    "empty_diff_blocked",
    "merge_pending",
)
RESOLVE_KEYS = ("ambiguities_pending_resolution", "premises_pending_verification")
VOCABULARY_ROWS = (
    "cw preflight <T> -c <C>",
    "cw lane set <C> <lane> max_parallel=N",
    "cw config concurrency set ceiling=N -c <C>",
    'cw review settle <file> --ticket <T> --reason "<why>" -c <C>',
)
LANE_SET_KEYS = "settable keys are `max_parallel` and `attempt_ceiling` only"

# Table state key -> the CASES row whose first next command the entry must give.
PARITY: dict[str, str] = {
    "attempt_cap_blocked": "rule6b_attempt_cap_blocked",
    "plan_scope_drift": "rule5_scope_drift_no_session",
    "codex_must_fix_findings": "rule6_must_fix_no_session",
    "review_confirm_must_fix": "rule6c_confirm_must_fix",
    "pending": "rule2_pending",
    "running": "rule3_running",
    "failed": "rule4_failed",
    "branch_behind_main": "rule11_branch_behind_main",
    "awaiting_operator": "rule8_awaiting_operator",
    "plan_pending_approval": "rule9_plan_gate",
    "review_pending_approval": "rule9_review_gate",
}

_ENTRY_START = "- **"
_BOLD_PREFIX_RE = re.compile(r"^- \*\*(?P<prefix>.+?)\*\*:")
_SPAN_RE = re.compile(r"`([^`\n]+)`")
_WHO_RE = re.compile(r"Who: (orchestrator|operator only)\b")
_PLACEHOLDER_RE = re.compile(r"<[^<>\s]+>")
_HAZARD_CITE_RE = re.compile(r"#\d+|\b(?:src|docs|tests)/[\w./-]+")
_VERSION_RE = re.compile(r"Written against cw (\d+)\.(\d+)\.(\d+)\b")
_NEXT_HEADING_RE = re.compile(r"^## ", re.MULTILINE)
_CW_PREFIX = "cw "
_ALTERNATION = "|"
_PLACEHOLDER_VALUE = "X"


@dataclass(frozen=True)
class Entry:
    """One ``- **<keys>**: <body>`` bullet of the state-to-command map."""

    prefix: str
    text: str

    @property
    def keys(self) -> list[str]:
        return _SPAN_RE.findall(self.prefix)

    @property
    def commands(self) -> list[str]:
        return [s for s in _SPAN_RE.findall(self.text) if s.startswith(_CW_PREFIX)]


def _skill(name: str) -> str:
    return (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


def _section(content: str, heading: str) -> str:
    """*content* from *heading* up to the next ``## `` heading."""
    start = content.index(heading) + len(heading)
    rest = content[start:]
    following = _NEXT_HEADING_RE.search(rest)
    return rest if following is None else rest[: following.start()]


def _content() -> str:
    return _skill(SKILL_NAME)


def _bullets(section: str) -> list[str]:
    """Top-level ``- `` bullets of *section*, continuation lines joined."""
    bullets: list[str] = []
    for line in section.splitlines():
        if line.startswith("- "):
            bullets.append(line)
        elif bullets and line.startswith(" ") and line.strip():
            bullets[-1] = f"{bullets[-1]} {line.strip()}"
    return bullets


def _entries() -> list[Entry]:
    entries: list[Entry] = []
    for bullet in _bullets(_section(_content(), STATE_HEADING)):
        if not bullet.startswith(_ENTRY_START):
            continue
        match = _BOLD_PREFIX_RE.match(bullet)
        assert match is not None, f"entry without a `**...**:` prefix: {bullet}"
        entries.append(Entry(prefix=match.group("prefix"), text=bullet))
    return entries


def _entry_for(key: str) -> Entry:
    hits = [entry for entry in _entries() if key in entry.keys]
    assert len(hits) == 1, f"{key!r} keys {len(hits)} entries"
    return hits[0]


def _known_vocabulary() -> set[str]:
    dispositions = {
        value
        for name, value in vars(dev_queue_mod).items()
        if name.endswith("_DISPOSITION") and isinstance(value, str)
    }
    return (
        {status.value for status in QueueItemStatus}
        | set(get_args(Status))
        | set(get_args(PrAttentionState))
        | set(KNOWN_BLOCKER_REASONS)
        | dispositions
        | set(HOLD_DISPOSITIONS)
        | set(DRAIN_DISPOSITIONS)
        | {reason.value for reason in DispatchSkipReason}
        | {LANE_PAUSED_SKIP_CODE, SCOPE_HINT_LARGE}
    )


def _click_paths() -> dict[tuple[str, ...], click.Command]:
    return dict(walk_click_tree(main))


def _leaf_options(leaf: click.Command) -> set[str]:
    opts = {
        opt
        for param in leaf.params
        if isinstance(param, click.Option)
        for opt in (*param.opts, *param.secondary_opts)
    }
    return opts | {HELP_FLAG}


def _resolve(span: str, paths: dict[tuple[str, ...], click.Command]) -> list[str]:
    """Problems resolving *span* against the Click tree (empty when it resolves)."""
    if _ALTERNATION in span:
        return [f"{span}: `|` alternation; spell each command separately"]
    tokens = shlex.split(_PLACEHOLDER_RE.sub(_PLACEHOLDER_VALUE, span))[1:]
    prefix_len = max(
        (n for n in range(1, len(tokens) + 1) if tuple(tokens[:n]) in paths),
        default=0,
    )
    leaf = paths.get(tuple(tokens[:prefix_len]))
    if prefix_len == 0 or leaf is None or isinstance(leaf, click.Group):
        return [f"{span}: does not name a leaf command"]
    options = _leaf_options(leaf)
    flags = [t.split("=", 1)[0] for t in tokens[prefix_len:] if t.startswith("-")]
    return [f"{span}: unknown flag {flag}" for flag in flags if flag not in options]


def _resolvable_spans() -> list[str]:
    content = _content()
    spans: list[str] = []
    for heading in (STATE_HEADING, SEMANTICS_HEADING, HAZARDS_HEADING):
        # Whitespace-collapsed, so a span wrapped across lines still pairs up.
        section = _norm(_section(content, heading))
        spans.extend(s for s in _SPAN_RE.findall(section) if s.startswith(_CW_PREFIX))
    return spans


def _placeholdered(command: str) -> str:
    return command.replace(f" {ACME_TICKET} ", f" {TICKET_PLACEHOLDER} ").replace(
        f"-c {ACME}", f"-c {CLIENT_PLACEHOLDER}"
    )


# --- tests ---


def test_skill_frontmatter() -> None:
    content = _content()
    assert content.startswith("---\n")
    frontmatter = content.split("---", 2)[1]
    assert f"name: {SKILL_NAME}" in frontmatter
    assert "description:" in frontmatter
    assert "orchestrate-sprint" in frontmatter


def test_map_has_entries() -> None:
    assert len(_entries()) >= len(PARITY)


def test_map_defers_to_show_next() -> None:
    section = _section(_content(), STATE_HEADING)
    assert f"`{SHOW_COMMAND}`" in section
    assert "authoritative" in section


def test_every_entry_declares_who() -> None:
    for entry in _entries():
        assert len(_WHO_RE.findall(entry.text)) == 1, entry.text
        assert entry.text.count("Who:") == 1, entry.text


@pytest.mark.parametrize("key", OPERATOR_ONLY_KEYS)
def test_human_kept_gates_are_operator_only(key: str) -> None:
    entry = _entry_for(key)
    assert _WHO_RE.findall(entry.text) == [WHO_OPERATOR]
    releases = [c for c in entry.commands if c.startswith(RELEASE_VERBS)]
    assert releases == [], entry.text


def test_other_entries_are_orchestrator_run() -> None:
    operator_entries = {_entry_for(key).text for key in OPERATOR_ONLY_KEYS}
    for entry in _entries():
        if entry.text not in operator_entries:
            assert _WHO_RE.findall(entry.text) == [WHO_ORCHESTRATOR], entry.text


@pytest.mark.parametrize("key", PR_HOLD_KEYS)
def test_pr_entries_keep_the_never_past_rule_and_drop_the_hold(key: str) -> None:
    entry = _entry_for(key)
    text = _norm(entry.text)
    for condition in (
        NEVER_PAST,
        "live PR state",
        "Do not create a sibling ticket/row",
    ):
        assert condition in text, (key, condition)
    assert RETIRED_HOLD not in text, entry.text
    assert "HOLD:" not in text, entry.text
    assert SHOW_COMMAND in entry.commands, entry.text
    assert not re.search(r"\bgh pr merge\b", text), entry.text
    assert not re.search(r"\bcw dev-queue approve\b", text), entry.text


def test_ci_failing_routes_by_row_status() -> None:
    entry = _entry_for("ci_failing")
    text = _norm(entry.text)
    for command in (
        SHOW_COMMAND,
        RECOVER_RED_COMMAND,
        REGRESS_COMMAND,
        REGRESS_FEEDBACK_COMMAND,
        WAIT_COMMAND,
    ):
        assert command in entry.commands, (command, entry.text)
    assert FROM_COMPLETED_COMMAND not in entry.commands, entry.text
    for condition in (
        "COMPLETED",
        "parked",
        "RUNNING",
        "shipped_pr_checks_failed",
        "`show`'s `next:` decides",
        "BEHIND",
        "(ADR-0022)",
        "`auto_fix_ci` recipe is configuration-gated",
        "may already have requeued the row",
        "do not force `recover-red-pr`",
        "do not re-arm by hand",
    ):
        assert condition.lower() in text.lower(), (condition, entry.text)
    assert not re.search(r"\bgh pr merge\b", text), entry.text


def test_merge_blocked_routes_by_row_status() -> None:
    entry = _entry_for("merge_blocked")
    text = _norm(entry.text)
    for command in (
        SHOW_COMMAND,
        FROM_COMPLETED_COMMAND,
        REGRESS_COMMAND,
        REGRESS_FEEDBACK_COMMAND,
        WAIT_COMMAND,
    ):
        assert command in entry.commands, (command, entry.text)
    assert RECOVER_RED_COMMAND not in entry.commands, entry.text
    for condition in (
        "repair_changelog_conflict",
        "repair_mechanical_conflict",
        "DIRTY",
        "never a rebase or force-push",
        "BEHIND alone has no merge-blocked attention or branch action",
        "Release an unarmed repair",
        "reset --hard origin/<branch>",
    ):
        assert condition in text, (condition, entry.text)


def test_merge_gate_blocked_requeues_after_the_blocking_pr_clears() -> None:
    entry = _entry_for("merge_gate_blocked")
    text = _norm(entry.text)
    assert SHOW_COMMAND in entry.commands, entry.text
    assert REQUEUE_COMMAND in entry.commands, entry.text
    for command in (REGRESS_COMMAND, FROM_COMPLETED_COMMAND, RECOVER_RED_COMMAND):
        assert command not in entry.commands, (command, entry.text)
    assert "merge or close" in text, entry.text
    assert "red or conflicted blocking PR is routed by its own row" in text, entry.text


def test_ci_failing_recover_red_matches_the_cli_first_command() -> None:
    row = make_red_row(alerted=True)
    first = next_commands(row, session=None)[0].command
    assert _placeholdered(first) == RECOVER_RED_COMMAND
    assert RECOVER_RED_COMMAND in _entry_for("ci_failing").commands


def test_ci_entry_describes_config_gated_recipe() -> None:
    text = _norm(_entry_for("ci_failing").text)
    assert "`auto_fix_ci` recipe is configuration-gated" in text
    assert "does not always run" in text


def test_table_commands_resolve_in_click_tree() -> None:
    paths = _click_paths()
    spans = _resolvable_spans()
    assert spans
    problems = [problem for span in spans for problem in _resolve(span, paths)]
    assert problems == [], "\n".join(problems)


def test_resolver_rejects_groups_unknown_flags_and_alternation() -> None:
    paths = _click_paths()
    assert _resolve("cw dev-queue requeue <T> -c <C> --from-failed", paths) == []
    assert _resolve("cw dev-queue", paths)
    assert _resolve("cw dev-queue requeue <T> --no-such-flag", paths)
    assert _resolve("cw dev-queue requeue <T> --from-failed|--from-cancelled", paths)
    assert _resolve("cw no-such-verb", paths)


def test_state_keys_are_known_vocabulary() -> None:
    known = _known_vocabulary()
    keys = [key for entry in _entries() for key in entry.keys]
    assert keys
    unknown = sorted(set(keys) - known)
    assert unknown == []


def test_body_backticks_are_not_keys() -> None:
    entry = _entry_for("plan_pending_approval")
    assert "plan_requeued" in entry.text
    assert "plan_requeued" not in entry.keys


@pytest.mark.parametrize(("key", "case_id"), sorted(PARITY.items()))
def test_first_command_parity_with_next_commands(key: str, case_id: str) -> None:
    case = CASES[case_id]
    first = next_commands(case.task, session=case.session())[0].command
    tokens = shlex.split(first)
    entry = _entry_for(key)
    verb = " ".join(tokens[:3])
    assert f"{verb} {TICKET_PLACEHOLDER} -c {CLIENT_PLACEHOLDER}" in entry.text, (
        f"{key}: expected {_placeholdered(first)!r}"
    )
    for flag in (t for t in tokens if t.startswith("--")):
        assert flag in entry.text, f"{key}: missing {flag} of {first!r}"


def test_catch_all_row_names_show_and_next() -> None:
    hits = [e for e in _entries() if e.prefix == CATCH_ALL_PREFIX]
    assert len(hits) == 1
    entry = hits[0]
    assert entry.keys == []
    assert f"`{SHOW_COMMAND}`" in entry.text
    assert "`next:`" in entry.text
    for state in CATCH_ALL_STATES:
        assert f"`{state}`" in entry.text, state


@pytest.mark.parametrize("row", VOCABULARY_ROWS)
def test_vocabulary_rows_present(row: str) -> None:
    content = _content()
    body = _section(content, STATE_HEADING) + _section(content, SEMANTICS_HEADING)
    assert f"`{row}`" in body
    assert _resolve(row, _click_paths()) == []


def test_vocabulary_rows_state_setter_limits() -> None:
    semantics = " ".join(_section(_content(), SEMANTICS_HEADING).split())
    assert LANE_SET_KEYS in semantics
    assert "are refused" in semantics
    assert "`--ticket` and `--reason` are both required" in semantics


@pytest.mark.parametrize("key", RESOLVE_KEYS)
def test_resolve_entry_matches_resolve_command(key: str) -> None:
    entry = _entry_for(key)
    verb, _, flag_part = RESOLVE_COMMAND.partition(" --")
    assert verb in entry.text
    assert f"--{flag_part.split()[0]}" in entry.text


CLEAN_MODE_KEYS = (
    "review_confirm_must_fix",
    "review_not_converging",
    "confirm_backend_unavailable",
    "review_blocked",
    "review_operator_actionable",
)
SETTLE_COMMAND = "cw review converge operator-settle"
REQUEUE_COMMAND = "cw dev-queue requeue <T> -c <C>"


@pytest.mark.parametrize("key", CLEAN_MODE_KEYS)
def test_clean_mode_entries_exist_once_and_are_orchestrator_run(key: str) -> None:
    entry = _entry_for(key)
    assert _WHO_RE.findall(entry.text) == [WHO_ORCHESTRATOR], entry.text


def test_confirm_backend_unavailable_entry_requeues_and_bounds_the_reason() -> None:
    entry = _entry_for("confirm_backend_unavailable")
    # Membership, not position: `show` is named first, `requeue` later.
    assert REQUEUE_COMMAND in entry.commands
    assert SHOW_COMMAND in entry.commands
    text = " ".join(entry.text.split())
    assert "backend is down, and only that" in text
    for cause in ("codex missing", "auth failure", "crash"):
        assert cause in text, cause
    assert "Three such parks with the same cause at the same sha" in text
    assert "escalates to an `agent_block`" in text
    assert "outside the uncharged class" in text
    assert "claim evidence" in text
    assert (
        "the real bound is the `blocked` park plus an explicit operator requeue" in text
    )
    assert "is charged only when the claim evidence" in text
    for content_failure in ("partial review", "unparseable output", "discarded unread"):
        assert content_failure in text, content_failure
    assert "surfaces as `agent_block` with the cause in `details`" in text
    assert "persists across foreground polling calls" in text
    assert "An interrupted poll can resume by job ID" in text
    assert "A terminal interruption or stale job surfaces as `agent_block`" in text


def test_review_not_converging_entry_releases_per_stop() -> None:
    entry = _entry_for("review_not_converging")
    assert SETTLE_COMMAND in " ".join(entry.text.split())
    assert any(c.startswith(SETTLE_COMMAND) for c in entry.commands)
    text = " ".join(entry.text.split())
    assert "A `no_progress` stop is terminal until a commit lands" in text
    assert "only re-emits it" in text
    assert "--regress" in text


def test_review_operator_actionable_entry_names_the_settle_flags_and_na_payload() -> (
    None
):
    entry = _entry_for("review_operator_actionable")
    settle = [c for c in entry.commands if c.startswith(SETTLE_COMMAND)]
    assert settle, entry.text
    for flag in ("--ticket-id", "-c", "--reason"):
        assert flag in settle[0].split(), settle[0]
    assert '"file":"N/A"' in entry.text
    assert REQUEUE_COMMAND in entry.commands


def test_review_blocked_entry_says_raising_max_cycles_releases_a_clean_cap_stop() -> (
    None
):
    text = " ".join(_entry_for("review_blocked").text.split())
    assert "raises `review.max_cycles`" in text
    assert "re-reviews the same tip under the new cap" in text
    assert REQUEUE_COMMAND in _entry_for("review_blocked").commands


def test_catch_all_row_names_the_unread_findings_agent_block() -> None:
    entry = next(e for e in _entries() if e.prefix == CATCH_ALL_PREFIX)
    text = " ".join(entry.text.split())
    assert "`agent_block`" in text
    assert "`unread_findings:`" in text
    assert "`failed_role:`" in text
    assert "same-tip `cw dev-queue requeue <T> -c <C>`" in text
    assert "NOT `--regress`" in text
    assert REQUEUE_COMMAND in entry.commands


def test_clean_mode_dispatch_sentences_are_in_command_semantics() -> None:
    semantics = " ".join(_section(_content(), SEMANTICS_HEADING).split())
    assert (
        "refuses with a dispatch message instead of falling back to `blocking`"
        in semantics
    )
    assert "`cw dev-queue add <T> -c <C> --lane <lane>`" in semantics
    assert "`cw review converge operator-settle`" in semantics
    assert '`file: "N/A"`' in semantics


def test_version_pin_well_formed_and_not_ahead() -> None:
    section = _section(_content(), VERSION_HEADING)
    pins = _VERSION_RE.findall(section)
    assert len(pins) == 1
    pinned = tuple(int(part) for part in pins[0])
    with (ROOT / "pyproject.toml").open("rb") as handle:
        project_version = tomllib.load(handle)["project"]["version"]
    current = tuple(int(part) for part in project_version.split(".")[:3])
    assert pinned <= current


def test_hazards_block_present() -> None:
    bullets = _bullets(_section(_content(), HAZARDS_HEADING))
    assert bullets
    for bullet in bullets:
        assert _HAZARD_CITE_RE.search(bullet), bullet


def test_review_confirm_must_fix_entry_names_both_releases() -> None:
    # #3042: override then finalize, or the impl regress.
    entry = _entry_for("review_confirm_must_fix")
    assert "--override-must-fix" in entry.text
    assert f"{REQUEUE_COMMAND} --stage finalize" in entry.text
    assert f"{REQUEUE_COMMAND} --stage impl --regress" in entry.text


def test_gate_timeout_entry_runs_gate_records_pass_then_requeues() -> None:
    # #3372: hand-run the timed-out gate, record the pass, then requeue.
    entry = _entry_for("gate_timeout")
    assert _WHO_RE.findall(entry.text) == [WHO_ORCHESTRATOR], entry.text
    assert "required CI" in entry.text
    assert "gate-pass record" in entry.text
    assert "no time limit" in entry.text
    assert f"`{REQUEUE_COMMAND}`" in entry.text
    assert entry.text.index("gate-pass record") < entry.text.index(REQUEUE_COMMAND)
    assert "Step 8 ship-it" in entry.text
    assert "record nothing" in entry.text
    assert all(_ALTERNATION not in command for command in entry.commands)
    # #3380: the entry covers the create path, which has no PR.
    assert "create path" in entry.text
    assert "no PR" in entry.text
    assert "If the row has a PR, confirm required CI" in entry.text
    # Gate jobs replaced the ceiling: the entry is legacy, for stored rows.
    assert "No longer produced" in entry.text
    assert "as a gate job with no time limit" in entry.text
    assert "under the same ceiling" not in entry.text


def test_gate_not_run_entry_reads_the_job_log_then_requeues() -> None:
    entry = _entry_for("gate_not_run")
    text = _norm(entry.text)
    assert _WHO_RE.findall(entry.text) == [WHO_ORCHESTRATOR], entry.text
    for token in (
        "nothing passed or failed",
        "not regressed",
        "no attempt charged",
        "`.cw/gate-jobs/*/output.log`",
        "`scripts/install-skills.sh`",
        "cw signals and kills nothing",
        "`pgrep -a -g <pgid>`",
        "`kill -TERM -- -<pgid>`",
        "create path has no PR",
        "Step 4c.5",
    ):
        assert token in text, token
    assert f"`{REQUEUE_COMMAND}`" in text
    assert text.index("`pgrep -a -g <pgid>`") < text.index(REQUEUE_COMMAND)
    assert all(_ALTERNATION not in command for command in entry.commands)


def test_awaiting_ci_evidence_entry_routes_each_flavor_and_both_escapes() -> None:
    # #3618: requeue once checks finish; red follows ci_failing; hold_error is
    # a script fix; a never-reporting check has two escapes and a manual undo.
    entry = _entry_for("awaiting_ci_evidence")
    text = _norm(entry.text)
    assert _WHO_RE.findall(entry.text) == [WHO_ORCHESTRATOR], entry.text
    for flavor in (
        "ci_evidence_deferred:",
        "ci_evidence_pending:",
        "ci_evidence_red:",
        "ci_evidence_hold_error:",
    ):
        assert f"`{flavor}`" in text, flavor
    assert f"`{REQUEUE_COMMAND}`" in text
    for command in (REGRESS_COMMAND, REGRESS_FEEDBACK_COMMAND):
        assert command in entry.commands, command
    assert "`ci_failing` parked-row route" in text
    assert "no timer fallback, ADR-0014" in text
    assert "quality_gates.ci_evidence" in text
    assert "cw dev-queue remove <T> -c <C>" in entry.commands
    assert '"$FINALIZE" ci-hold release --repo-path <worktree>' in text
    assert not re.search(r"\bgh pr merge\b", text), entry.text
