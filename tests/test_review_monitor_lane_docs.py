"""Doc pins for the review-monitor / non-Claude lane exclusion (#3940).

The prose that tells an operator (and the review-monitor agent) how a PR stays
out of review-monitor, how a drop sticks and how a lane opts in is pinned here:
``review-monitor.md`` Step 0.6 and its ``drop`` row, the runbook block, the
config reference, and the one marker literal that three files must spell the
same way.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests._shared.workflow_text import (
    _bash_fences,
    _cmd,
    changelog_entry,
    changelog_text,
)

_ROOT = Path(__file__).resolve().parent.parent
_MARKER = "<!-- cw-review-monitor: exclude -->"
_FINALIZE_RESULT = "src/cw/stage_verification/finalize_result.py"
_DISCOVERY = ".claude/scripts/review_monitor_lib/discovery.py"
_REGISTER_LINE = re.compile(r"review_monitor\.py\s+register\b")


def _read(relpath: str) -> str:
    return (_ROOT / relpath).read_text(encoding="utf-8")


def _between(content: str, start: str, end: str) -> str:
    begin = content.index(start)
    return content[begin : content.index(end, begin)]


def _step_0_6() -> str:
    return _between(_cmd("review-monitor.md"), "### Step 0.6", "### Step 1")


def _doc_files() -> list[Path]:
    roots = [_ROOT / ".claude" / "commands", _ROOT / ".claude" / "skills"]
    return sorted(path for root in roots for path in root.rglob("*.md"))


def _register_statements(fence: str) -> list[str]:
    """Each ``review_monitor.py register ...`` statement, continuations joined."""
    joined = re.sub(r"\\\n\s*", " ", fence)
    return [line for line in joined.splitlines() if _REGISTER_LINE.search(line)]


class TestReviewMonitorCommand:
    def test_step_0_6_requests_body(self) -> None:
        step = _step_0_6()
        listing = _between(step, "gh pr list --repo <entry.repo>", "```")
        json_flag = listing.split("--json ", 1)[1].split()[0]
        assert "body" in json_flag.split(",")

    def test_step_0_6_filters_on_the_marker_after_the_branch_prefix(self) -> None:
        step = _step_0_6()
        prefix = step.index('select(.headRefName | test("^(auto-dev|dev)/"))')
        typed = step.index('select(.body | type == "string")')
        marker = step.index(f'== "{_MARKER}"')
        assert prefix < typed < marker

    def test_step_0_6_jq_program_has_no_single_quote(self) -> None:
        fence = _between(_step_0_6(), "gh pr list --repo <entry.repo>", "```")
        program = fence.split("--jq '", 1)[1].rsplit("'", 1)[0]
        assert "'" not in program

    def test_drop_row_carries_repo_and_says_it_sticks(self) -> None:
        row = next(
            line
            for line in _cmd("review-monitor.md").splitlines()
            if line.startswith("| `drop <N>`")
        )
        assert "drop <N> --repo <owner/repo>" in row
        assert "sticks" in row
        assert "--undrop" in row

    def test_enrolment_section_names_marker_opt_in_and_drop(self) -> None:
        text = _cmd("review-monitor.md")
        section = _between(
            text, "## Which PRs are enrolled automatically", "## Poll Cycle"
        )
        assert _MARKER in section
        assert "review_monitor_opt_in" in section
        assert "--undrop" in section
        assert '"registered": false, "dropped": true' in section

    def test_step_4b_arm_passes_the_ui_evidence_gate(self) -> None:
        fences = "\n".join(_bash_fences(_cmd("review-monitor.md")))
        assert (
            'prep_pr_finalize.py arm-automerge <N> --repo-path "<repo_path>" '
            '--head-sha "$HEAD_SHA" '
            '--require-ui-evidence "$(git rev-parse --show-toplevel)"'
        ) in fences
        assert (
            "auto-merge arm failed or was refused (see gh_stderr in the JSON "
            "above) — PR left unarmed; report in Step 5"
        ) in fences

    def test_ui_evidence_refusal_is_documented_as_a_hold(self) -> None:
        text = _cmd("review-monitor.md")
        assert "A `ui_evidence_*` refusal is a hold" in text
        assert "never run `gh pr merge` yourself" in text


class TestNoRegisterCallerUndrops:
    @pytest.mark.parametrize("flag", ["--undrop", "--auto"])
    def test_no_fenced_register_passes_the_flag(self, flag: str) -> None:
        offenders = [
            f"{path.relative_to(_ROOT)}: {statement.strip()}"
            for path in _doc_files()
            for fence in _bash_fences(path.read_text(encoding="utf-8"))
            for statement in _register_statements(fence)
            if flag in statement
        ]
        assert offenders == []

    def test_the_scan_sees_register_statements(self) -> None:
        """Guard the guard: the scan must find the real call sites."""
        found = [
            statement
            for path in _doc_files()
            for fence in _bash_fences(path.read_text(encoding="utf-8"))
            for statement in _register_statements(fence)
        ]
        assert found


class TestOperatorDocs:
    @pytest.mark.parametrize(
        "relpath", ["docs/dispatch-runbook.md", "config/CONFIG_REFERENCE.md"]
    )
    def test_names_opt_in_marker_and_undrop(self, relpath: str) -> None:
        text = _read(relpath)
        assert "review_monitor_opt_in" in text
        assert _MARKER in text
        assert "--undrop" in text

    def test_runbook_block_covers_the_operator_rules(self) -> None:
        text = _read("docs/dispatch-runbook.md")
        block = _between(
            text,
            "**review-monitor and non-Claude lanes (#3940).**",
            "**Arm-refusal repairs (#3939).**",
        )
        assert "backend: codex" in block
        assert "replaces the client's wholesale" in block
        assert "Hand-deleting the marker line is not a lasting control" in block
        assert "monitor_dropped" in block
        assert "--require-ui-evidence" in block
        assert "scripts/install-skills.sh" in block

    def test_runbook_no_longer_calls_the_exposure_open(self) -> None:
        text = _read("docs/dispatch-runbook.md")
        assert "This exposure is tracked in #3940" not in text
        assert "A per-client or per-lane opt-in is a separate operator" not in text

    def test_config_reference_yaml_sets_backend_explicitly(self) -> None:
        text = _read("config/CONFIG_REFERENCE.md")
        section = _between(
            text, "### review-monitor Opt-In (#3940)", "### Codex Reasoning Effort"
        )
        assert "backend: codex" in section
        assert "review_monitor_opt_in: true" in section
        assert "rejects a config that sets it" in section


class TestMarkerLiteral:
    @pytest.mark.parametrize(
        "relpath", [_FINALIZE_RESULT, _DISCOVERY, ".claude/commands/review-monitor.md"]
    )
    def test_marker_literal_matches(self, relpath: str) -> None:
        assert _MARKER in _read(relpath)


class TestChangelog:
    def test_the_change_is_recorded(self) -> None:
        text = changelog_text()
        added = changelog_entry("review-monitor no longer enrols PRs")
        assert "review_monitor_opt_in" in added
        assert "--undrop" in added
        assert "A review-monitor `drop` now sticks (#3940)" in text
        assert "auto-fix never arms a PR whose UI changes lack evidence" in text
        assert "names the required `--repo` (#3940)" in text
