"""Tests for cw.schema — schema inspection commands."""

from __future__ import annotations

import json

from click.testing import CliRunner

from cw.cli import main
from cw.models import TicketTask
from cw.models.ticket_view import TICKET_VIEW_SCHEMA_VERSION
from cw.schema import REGISTRY
from tests._review_history_helpers import (
    ROUND_STAGE_SECONDS,
    STAGE_SECONDS_DOC,
    STAGE_SECONDS_GATE,
    STAGE_SECONDS_QUEUED,
    STAGE_SECONDS_REPAIRING,
    STAGE_SECONDS_REVIEWING,
    SUMMARY_AS_OF,
    SUMMARY_STAGE_SECONDS,
    WALL_SECONDS,
)
from tests._shared.workflow_text import _norm


class TestSchemaList:
    def test_list_contains_all_schemas(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "list"])
        assert result.exit_code == 0
        assert "auto-dev-result" in result.output
        assert "ticket-task" in result.output
        assert "session" in result.output
        assert "review-verdict" in result.output
        assert "ticket-view" in result.output
        assert "review-history" in result.output
        assert "review-engine-summary" in result.output
        assert "review-engine-manifest" in result.output
        assert "bindings" in result.output
        assert "harness-capabilities" in result.output

    def test_list_json_is_valid_array(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "list", "--json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert isinstance(parsed, list)
        assert "auto-dev-result" in parsed
        assert "ticket-task" in parsed
        assert "session" in parsed
        assert "review-verdict" in parsed
        assert "ticket-view" in parsed
        assert "review-history" in parsed
        assert "review-engine-summary" in parsed
        assert "review-engine-manifest" in parsed
        assert "pr-channel-event" in parsed
        assert "bindings" in parsed
        assert "harness-capabilities" in parsed
        assert len(parsed) == 11


class TestSchemaShow:
    def test_json_format_parses(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "auto-dev-result", "--format=json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "properties" in parsed
        assert "required" in parsed

    def test_json_format_no_envelope(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "auto-dev-result", "--format=json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "cw_version" not in parsed
        assert "generated_at" not in parsed

    def test_tldr_includes_status_enums(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "auto-dev-result", "--format=tldr"]
        )
        assert result.exit_code == 0
        assert "shipped" in result.output
        assert "blocked" in result.output

    def test_tldr_tier_is_conditional(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "auto-dev-result", "--format=tldr"]
        )
        assert result.exit_code == 0
        # tier is | None, so tldr must NOT say it's unconditionally required
        # It should either show "null" in its type or show a condition annotation
        assert "stage1_plan" in result.output or "null" in result.output

    def test_tldr_ticket_task(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-task", "--format=tldr"])
        assert result.exit_code == 0

    def test_json_ticket_task_blocked_on_pr_advertises_int_ref_or_null(self) -> None:
        """#3634 R10: the persisted row accepts an int, a {repo, number} or null."""
        expected_any_of = [
            {"type": "integer", "minimum": 1},
            {
                "type": "object",
                "properties": {
                    "repo": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "default": None,
                    },
                    "number": {"type": "integer", "minimum": 1},
                },
                "required": ["number"],
            },
            {"type": "null"},
        ]
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-task", "--format=json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        field = parsed["properties"]["blocked_on_pr"]
        assert field["anyOf"] == expected_any_of
        assert field["default"] is None
        assert "blocked_on_pr" not in parsed.get("required", [])
        # blocked_on_pr stays inline (never a $ref). Since #3791 a $defs/PrRef
        # exists, but only MergePrerequisite.pr refers to it.
        assert "$ref" not in json.dumps(field)
        defs = parsed.get("$defs", {})
        referrers = [
            name
            for name, schema in defs.items()
            if "#/$defs/PrRef" in json.dumps(schema)
        ]
        assert referrers == ["MergePrerequisite"]
        assert "#/$defs/PrRef" not in json.dumps(parsed["properties"])
        serialization = TicketTask.model_json_schema(mode="serialization")
        assert serialization["properties"]["blocked_on_pr"]["anyOf"] == expected_any_of
        tldr = runner.invoke(main, ["schema", "show", "ticket-task", "--format=tldr"])
        assert tldr.exit_code == 0
        assert "  blocked_on_pr: integer | object | null" in tldr.output.splitlines()

    def test_json_ticket_task_base_branch_pins_the_resolved_value_description(
        self,
    ) -> None:
        """#3781: the description says the stored value is not the resolved one."""
        expected = (
            "The branch this row merges into; null means the client's default"
            " branch. This is the stored value, not the resolved one. Workers get"
            " the resolved value (this field, else the client's default_branch) as"
            " the top-level base_branch key of .claude/cw-context.json, always a"
            " non-empty string."
        )
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-task", "--format=json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        field = parsed["properties"]["base_branch"]
        assert field["description"] == expected
        assert field["default"] is None
        assert field["anyOf"] == [{"type": "string"}, {"type": "null"}]
        assert "base_branch" not in parsed.get("required", [])

    def test_tldr_session(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "session", "--format=tldr"])
        assert result.exit_code == 0

    def test_unknown_schema_errors(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "unknown-schema"])
        assert result.exit_code != 0
        assert "unknown-schema" in result.output.lower()


class TestSchemaShowReviewVerdict:
    def test_json_format_parses(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "review-verdict", "--format=json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "blocking" in parsed["properties"]
        assert "must_fix" in parsed["properties"]
        assert "reviewed_sha" in parsed["properties"]
        assert "stripped_escalations" in parsed["properties"]
        assert "EscalationMetadata" in parsed["$defs"]
        assert "StrippedEscalation" in parsed["$defs"]

    def test_tldr_renders(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "review-verdict", "--format=tldr"]
        )
        assert result.exit_code == 0
        assert "blocking" in result.output


class TestSchemaShowTicketView:
    """The ``cw dev-queue show --json`` contract (#2691)."""

    def test_json_format_parses(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-view", "--format=json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "schema_version" in parsed["properties"]
        assert "next" in parsed["properties"]
        assert "NextCommand" in parsed["$defs"]

    def test_json_fix_agent_is_an_additive_optional_field(self) -> None:
        """#3963: ``fix_agent`` is optional, pinned, and needs no version bump."""
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-view", "--format=json"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "fix_agent" in parsed["properties"]
        assert "fix_agent" not in parsed.get("required", [])
        assert (
            parsed["properties"]["fix_agent"]["description"]
            == "The fix agent a row mid fix-loop handoff is waiting on; null unless"
            " pending_fix_dispatch or fix_dispatch_session_id is set."
        )
        fix_agent_def = parsed["$defs"]["FixAgentView"]
        assert fix_agent_def["additionalProperties"] is False
        assert (
            fix_agent_def["properties"]["pending_dispatch"]["description"]
            == "True while the fix handoff is recorded and no fix session has been"
            " dispatched yet."
        )
        assert (
            fix_agent_def["properties"]["session"]["description"]
            == "The fix session named by fix_dispatch_session_id, in the same shape as"
            " session; null while the dispatch is pending. A null status means the"
            " session is no longer in state."
        )
        # Additive: the contract version does not move.
        assert TICKET_VIEW_SCHEMA_VERSION == 1

    def test_tldr_renders(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "show", "ticket-view", "--format=tldr"])
        assert result.exit_code == 0
        assert "schema_version" in result.output


class TestSchemaShowReviewHistory:
    """The ``cw review history --json`` contract (#2790)."""

    def test_json_format_parses(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "review-history", "--format=json"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "schema_version" in parsed["properties"]
        assert "rounds" in parsed["properties"]
        assert "RoundView" in parsed["$defs"]

    def test_sources_carries_the_closed_enum(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "review-history", "--format=json"]
        )
        assert result.exit_code == 0
        items = json.loads(result.output)["properties"]["sources"]["items"]
        assert items["enum"] == [
            "ledger",
            "verdict_files",
            "sentinel",
            "row_dispositions",
            "events",
        ]

    def test_round_kind_names_the_delta_round(self) -> None:
        """``delta`` is a recorded view kind again (#2980, open enum)."""
        result = CliRunner().invoke(
            main, ["schema", "show", "review-history", "--format=json"]
        )
        assert result.exit_code == 0
        kind = json.loads(result.output)["$defs"]["RoundView"]["properties"]["kind"]
        assert "delta" in kind["enum"]
        assert (
            "`delta` (a cw-recorded round over only the conflict resolution of a "
            "default-branch merge)"
        ) in kind["description"]

    def test_stage_seconds_block_carries_the_documented_strings(self) -> None:
        """#3792: four nullable numbers, shared by every round and the summary."""
        result = CliRunner().invoke(
            main, ["schema", "show", "review-history", "--format=json"]
        )
        assert result.exit_code == 0
        defs = json.loads(result.output)["$defs"]
        block = defs["StageSeconds"]
        assert block["description"] == STAGE_SECONDS_DOC
        expected = {
            "queued": STAGE_SECONDS_QUEUED,
            "reviewing": STAGE_SECONDS_REVIEWING,
            "repairing": STAGE_SECONDS_REPAIRING,
            "gate": STAGE_SECONDS_GATE,
        }
        assert set(block["properties"]) == set(expected)
        for name, description in expected.items():
            prop = block["properties"][name]
            assert prop["anyOf"] == [{"type": "number"}, {"type": "null"}], name
            assert prop["description"] == description, name

    def test_round_and_summary_reference_the_stage_seconds_block(self) -> None:
        result = CliRunner().invoke(
            main, ["schema", "show", "review-history", "--format=json"]
        )
        assert result.exit_code == 0
        defs = json.loads(result.output)["$defs"]
        round_props = defs["RoundView"]["properties"]
        summary_props = defs["HistorySummary"]["properties"]
        for prop, description in (
            (round_props["stage_seconds"], ROUND_STAGE_SECONDS),
            (summary_props["stage_seconds"], SUMMARY_STAGE_SECONDS),
        ):
            assert "#/$defs/StageSeconds" in json.dumps(prop)
            assert prop["description"] == description
        assert round_props["wall_seconds"]["description"] == WALL_SECONDS
        as_of = summary_props["stage_seconds_as_of"]
        assert as_of["anyOf"] == [{"type": "string"}, {"type": "null"}]
        assert as_of["description"] == SUMMARY_AS_OF

    def test_tldr_renders(self) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["schema", "show", "review-history", "--format=tldr"]
        )
        assert result.exit_code == 0
        assert "schema_version" in result.output


class TestSchemaStageOutput:
    def test_valid_stage_returns_json_with_properties(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "stage-output", "impl"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "properties" in parsed

    def test_invalid_stage_errors_with_bad_value(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["schema", "stage-output", "bogus"])
        assert result.exit_code != 0
        assert "bogus" in result.output.lower()

    def test_all_stages_return_identical_schema(self) -> None:
        runner = CliRunner()
        result_impl = runner.invoke(main, ["schema", "stage-output", "impl"])
        result_plan = runner.invoke(main, ["schema", "stage-output", "plan"])
        assert result_impl.exit_code == 0
        assert result_plan.exit_code == 0
        assert result_impl.output == result_plan.output


class TestSchemaShowReviewEngineSummary:
    """``cw schema show review-engine-summary`` (#3036)."""

    def test_json_format(self) -> None:
        result = CliRunner().invoke(
            main, ["schema", "show", "review-engine-summary", "--format=json"]
        )
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        for key in ("schema_version", "findings", "counts"):
            assert key in parsed["properties"]
        assert "EngineFinding" in parsed["$defs"]
        assert parsed["additionalProperties"] is False

    def test_tldr_format(self) -> None:
        result = CliRunner().invoke(
            main, ["schema", "show", "review-engine-summary", "--format=tldr"]
        )
        assert result.exit_code == 0, result.output
        assert "schema_version" in result.output


class TestSchemaShowReviewEngineManifest:
    """``cw schema show review-engine-manifest`` (#3216)."""

    def test_json_format(self) -> None:
        result = CliRunner().invoke(
            main, ["schema", "show", "review-engine-manifest", "--format=json"]
        )
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        for key in ("manifest_version", "backends", "roles", "aggregation_prompt"):
            assert key in parsed["properties"]
        assert "EngineRole" in parsed["$defs"]
        assert parsed["additionalProperties"] is False
        assert parsed["properties"]["backends"]["items"]["enum"] == ["codex"]

    def test_json_format_carries_the_completion_check_bounds(self) -> None:
        # #3885: the optional key is exported with its timeout bounds and default.
        result = CliRunner().invoke(
            main, ["schema", "show", "review-engine-manifest", "--format=json"]
        )
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        refs = [
            option.get("$ref")
            for option in parsed["properties"]["completion_check"]["anyOf"]
        ]
        assert "#/$defs/EngineCompletionCheck" in refs
        assert "completion_check" not in parsed["required"]
        check = parsed["$defs"]["EngineCompletionCheck"]
        assert check["additionalProperties"] is False
        assert check["required"] == ["path"]
        timeout = check["properties"]["timeout_seconds"]
        assert (timeout["minimum"], timeout["maximum"]) == (1, 900)
        assert timeout["default"] == 300

    def test_tldr_format(self) -> None:
        result = CliRunner().invoke(
            main, ["schema", "show", "review-engine-manifest", "--format=tldr"]
        )
        assert result.exit_code == 0, result.output
        assert "EngineManifest" in result.output
        assert "manifest_version" in result.output
        assert "aggregation_prompt" in result.output


class TestSchemaShowDocstringTracksRegistry:
    """The ``schema show`` help lists every registered schema, sorted."""

    def test_help_lists_sorted_registry(self) -> None:
        result = CliRunner().invoke(main, ["schema", "show", "--help"])
        assert result.exit_code == 0
        help_text = _norm(result.output)
        assert f"Available schemas: {', '.join(sorted(REGISTRY))}." in help_text
        for name in REGISTRY:
            assert name in help_text
