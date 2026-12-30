"""CI gate: smoke-import every .claude script to catch import-time defects."""

from __future__ import annotations

import os
import subprocess
import sys

GROUPS: list[tuple[str, list[str]]] = [
    (
        ".claude/scripts",
        [
            "check_changelog_frozen",
            "check_hook_pins",
            "check_impl_guard_staleness",
            "check_merge_gate_overlap",
            "check_must_fix_override",
            "check_plan_scope_conformance",
            "check_premise_evidence",
            "check_ticket_quotes",
            "classify_merge_conflict",
            "gate_job",
            "gate_key",
            "gate_slot",
            "landing_citations",
            "post_review",
            "prep_pr_finalize",
            "prep_pr_state",
            "replay_rule_bar_gate",
            "review_monitor",
            "review_monitor_lib.attention",
            "review_monitor_lib.check",
            "review_monitor_lib.cli",
            "review_monitor_lib.comment_reviews",
            "review_monitor_lib.delta",
            "review_monitor_lib.discovery",
            "review_monitor_lib.escalation",
            "review_monitor_lib.inbox",
            "review_monitor_lib.lifecycle",
            "review_monitor_lib.models",
            "review_monitor_lib.notify",
            "review_monitor_lib.shell",
            "review_monitor_lib.state",
            "review_monitor_lib.status",
            "review_monitor_lib.threads",
            "utils.ui_evidence",
        ],
    ),
    (".claude/skills/cw-fanout/scripts", ["wave_status"]),
    (".claude/skills/cw-followup/scripts", ["parse_sentinel", "render_decisions"]),
    (".claude/skills/cw-validate-result/scripts", ["validate_sentinel"]),
]


def main() -> int:
    failed: list[str] = []
    for pythonpath, modules in GROUPS:
        env = {**os.environ, "PYTHONPATH": pythonpath}
        for module in modules:
            result = subprocess.run(
                [sys.executable, "-c", f"import {module}"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                stderr = result.stderr.strip()
                msg = f"FAIL {module} (PYTHONPATH={pythonpath}): {stderr}"
                print(msg, file=sys.stderr)
                failed.append(module)
    if failed:
        print(f"\n{len(failed)} module(s) failed to import.", file=sys.stderr)
        return 1
    print(f"All {sum(len(m) for _, m in GROUPS)} modules imported successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
