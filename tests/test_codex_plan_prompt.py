"""Tests for cw.codex_plan._prompt: docs root, prefetch, prompt (#3060 R3, R4)."""

from __future__ import annotations

import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import cw
import cw.codex_plan._prompt as prompt_module
from cw.bindings_block import BINDINGS_BEGIN, render_bindings_block
from cw.codex_plan._prompt import (
    AGENT_ANALYSIS_LABEL,
    COMMENTS_GRANT_NOTHING_RULE,
    RESOLUTIONS_SECTION,
    RESUME_SECTION,
    TICKET_SECTION,
    TICKET_TEXT_MAX_CHARS,
    ResumeFacts,
    command_docs_root,
    prefetch_ticket,
    render_plan_prompt,
    render_posting_section,
    render_ticket_text,
    ticket_text_from_snapshot,
)
from cw.codex_plan._result import ResumeDraft
from cw.codex_plan._settle import DEFERRED_STUB
from cw.contract_manifest import CLAUDE_ONLY_DENYLIST, RenderError, render_stage_prompt
from cw.contract_manifest._render import _PLAN_CODEX_ADDENDUM, _STAGE_DOCS
from cw.gh import (
    _PLAN_MARKER,
    AGENT_COMMENT_MARKER,
    PIPELINE_FIXED_HEADERS,
)
from cw.gh.issues import PLAN_APPROVED_AUDIT_PREFIX, RESOLUTIONS_MARKER
from cw.models import CODEX_BACKEND, Stage
from cw.models.bindings import Harness
from cw.models.operator_resolution import OperatorResolution
from cw.models.posted_comment import ClaimedComment
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    LeadingBlock,
    render_leading_block,
)
from cw.plan_review import decision_park_heading
from cw.posted_comments import CLAIMED_COMMENT_LABEL, HELD_COMMENT_LABEL
from cw.ticket_snapshot import record_snapshot
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.plan_park_builders import park_comment_raw
from tests._shared.plan_round_harness import (
    PLAN,
    gap_and_decision,
    snapshot,
    stations,
)
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._tool_fakes import FakeGhCli, plan_sentinel, plan_turn_result, stdin_contains
from tests.test_codex_plan_run import (
    LARGE_PLAN,
    PLAN_TURN,
    TICKET,
    _other_tracker,
    add_stations,
    add_turn,
    harness,
    park_text,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.ticket_snapshot import SnapshotComment, TicketSnapshot
    from tests.test_codex_plan_run import Harness as PlanHarness

__all__ = ["harness"]

_REPO_ROOT = Path(__file__).resolve().parents[1]
_COMMANDS_ROOT = _REPO_ROOT / ".claude" / "commands"

_TICKET = "4242"
_BLOCK = render_bindings_block(bindings_github_cli(), Harness.CODEX, ticket_id=_TICKET)


_POSTING = render_posting_section(_TICKET, "acme", plan_only=False, github=True)


def _prefetch(
    cwd: Path, *, claimed: tuple[str, ...] = (), held: bool = False
) -> prompt_module.TicketText | None:
    return prefetch_ticket(_TICKET, cwd=cwd, claimed_ids=frozenset(claimed), held=held)


def _snapshot_text(
    snapshot: TicketSnapshot, *, claimed: tuple[str, ...] = (), held: bool = False
) -> prompt_module.TicketText:
    return ticket_text_from_snapshot(
        snapshot, claimed_ids=frozenset(claimed), held=held
    )


def _render(
    *,
    resume: ResumeDraft | None = None,
    facts: ResumeFacts | None = None,
    claimed: tuple[str, ...] = (),
    resolutions: str | None = None,
) -> str:
    return render_plan_prompt(
        ticket_id=_TICKET,
        client_name="acme",
        docs_root=_COMMANDS_ROOT,
        resume=resume,
        bindings_block=_BLOCK,
        github=True,
        facts=facts,
        claimed_ids=frozenset(claimed),
        resolutions_section=resolutions,
    )


def _resume(body: str = "## Summary\n\nDRAFT-LINE-XYZ\n") -> ResumeDraft:
    return ResumeDraft(text=body, leading="", body=body, fingerprint="a" * 64)


class TestCommandDocsRoot:
    def test_checkout_resolves_to_the_repo_commands(self) -> None:
        assert command_docs_root() == _COMMANDS_ROOT

    def test_packaged_dir_wins_over_the_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        packaged = tmp_path / "packaged"
        monkeypatch.setattr(
            prompt_module, "_packaged_commands_dir", lambda *_a, **_k: packaged
        )
        monkeypatch.setattr(
            prompt_module,
            "_checkout_commands_dir",
            lambda *_a, **_k: tmp_path / "checkout",
        )
        assert command_docs_root() == packaged

    def test_checkout_is_the_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            prompt_module, "_packaged_commands_dir", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            prompt_module, "_checkout_commands_dir", lambda *_a, **_k: tmp_path
        )
        assert command_docs_root() == tmp_path

    def test_both_absent_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            prompt_module, "_packaged_commands_dir", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            prompt_module, "_checkout_commands_dir", lambda *_a, **_k: None
        )
        assert command_docs_root() is None

    def test_docs_param_requires_every_named_doc_present(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").write_text("a", encoding="utf-8")
        assert prompt_module._has_plan_docs(tmp_path, ("a.md",))
        assert not prompt_module._has_plan_docs(tmp_path, ("a.md", "b.md"))
        assert not prompt_module._has_plan_docs(tmp_path)

    def test_default_docs_are_the_plan_docs(self) -> None:
        assert command_docs_root() == command_docs_root(prompt_module.PLAN_DOCS)

    def test_docs_are_threaded_positionally_to_both_seams(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: list[tuple[str, tuple[str, ...]]] = []

        def _record(name: str, result: Path | None) -> object:
            def _seam(docs: tuple[str, ...]) -> Path | None:
                seen.append((name, docs))
                return result

            return _seam

        monkeypatch.setattr(
            prompt_module, "_packaged_commands_dir", _record("packaged", None)
        )
        monkeypatch.setattr(
            prompt_module, "_checkout_commands_dir", _record("checkout", tmp_path)
        )
        assert command_docs_root(("x.md",)) == tmp_path
        assert seen == [("packaged", ("x.md",)), ("checkout", ("x.md",))]

    def test_a_package_dir_without_the_docs_is_skipped(self) -> None:
        # A source checkout ships no cw/data/commands.
        assert prompt_module._packaged_commands_dir() is None

    def test_a_non_checkout_install_has_no_checkout_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_pkg = tmp_path / "site-packages" / "cw"
        fake_pkg.mkdir(parents=True)
        monkeypatch.setattr(cw, "__file__", str(fake_pkg / "x.py"))
        assert prompt_module._checkout_commands_dir() is None


def test_wheel_force_includes_every_impl_doc() -> None:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for name in _STAGE_DOCS["impl"]:
        assert force[f".claude/commands/{name}"] == f"cw/data/commands/{name}"


def test_wheel_force_includes_every_plan_doc() -> None:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for name in _STAGE_DOCS["plan"]:
        assert force[f".claude/commands/{name}"] == f"cw/data/commands/{name}"


class TestRender:
    def test_contract_is_the_renderer_output_for_the_real_ticket(self) -> None:
        text = _render()
        contract = render_stage_prompt(
            "plan", CODEX_BACKEND, docs_root=_COMMANDS_ROOT, ticket_id=_TICKET
        )
        assert text == f"{contract}\n{_POSTING}\n{_BLOCK}"
        preamble = text.splitlines()[0]
        assert f"ticket {_TICKET}" in preamble
        assert "<ticket-id>" not in preamble

    def test_bindings_block_is_last_once_and_the_addendum_precedes_it(self) -> None:
        text = _render()
        assert text.rstrip("\n").endswith(_BLOCK.rstrip("\n"))
        assert text.count(BINDINGS_BEGIN) == 1
        assert _PLAN_CODEX_ADDENDUM.rstrip("\n") in text
        assert text.index(_PLAN_CODEX_ADDENDUM.splitlines()[0]) < text.index(
            BINDINGS_BEGIN
        )
        assert "stage1_plan" in _PLAN_CODEX_ADDENDUM
        assert "lines_actual null" in _PLAN_CODEX_ADDENDUM

    def test_injected_sections_follow_the_addendum(self) -> None:
        draft = _resume("## Summary\n\nDraft with Agent tool phrase\n")
        text = _render(resume=draft, resolutions="R1: BOUND", claimed=("IC_1",))
        order = [
            _PLAN_CODEX_ADDENDUM.splitlines()[0],
            '- "IC_1"',
            f"=== BEGIN CW-INJECTED: {RESOLUTIONS_SECTION} ===",
            f"=== BEGIN CW-INJECTED: {RESUME_SECTION} ===",
            "## Posting",
            BINDINGS_BEGIN,
        ]
        positions = [text.index(needle) for needle in order]
        assert positions == sorted(positions), positions
        # The denylist guards the contract, not the draft's own data.
        assert "Agent tool" in text

    def test_the_grants_rule_excepts_a_binding_trust_report_entry(self) -> None:
        """#4601: a literal needle, so the constant cannot be reworded unseen."""
        section = _resolutions_section(_render(resolutions="R1: BOUND"))
        rule = " ".join(section.split())
        assert "trust report marks binding: true" in rule

    def test_the_turn_reads_the_ticket_itself(self) -> None:
        """#4601: cw injects no ticket text, and lists the reported ids."""
        assert TICKET_SECTION not in _render().split(_PLAN_CODEX_ADDENDUM)[-1]
        assert "counts as agent analysis for grants" in _render(claimed=("IC_1",))

    def test_the_posting_section_renders_then_posts(self) -> None:
        assert f'cw plan-comment {_TICKET} -c acme > "$body"' in _POSTING
        assert "--plan-only" not in _POSTING
        assert "cw post-comment" in _POSTING
        assert "Post nothing when your status is blocked or no_op" in _POSTING
        revision = render_posting_section(_TICKET, "acme", plan_only=True, github=True)
        assert f'cw plan-comment {_TICKET} -c acme --plan-only > "$body"' in revision

    def test_an_unposted_park_is_printed_with_the_rule_that_answers_name_it(
        self,
    ) -> None:
        park = f"1. Which store?\n\n{decision_park_heading(2)}"
        text = _render(
            resume=_resume(), facts=ResumeFacts(park_ordinal=2, unposted_park=park)
        )
        section = text.split(f"BEGIN CW-INJECTED: {RESUME_SECTION}")[1]
        assert park in section
        assert "only when it names the item id: R2.A1\n\n" in section
        without = _render(resume=_resume(), facts=ResumeFacts(park_ordinal=2))
        assert decision_park_heading(2) not in without

    def test_a_ledger_numbered_park_says_its_ordinal_stands(self) -> None:
        marker = f"BEGIN CW-INJECTED: {RESUME_SECTION}"
        facts = ResumeFacts(park_ordinal=3, ledger_numbered=True)
        section = _render(resume=_resume(), facts=facts).split(marker)[1]
        assert (
            "park ordinal: 3 (settlement item ids: R3.A<n>/R3.P<n>)\n"
            "cw numbered this park from its plan ledger: "
        ) in section
        assert "this ordinal stands whatever the ticket's" in section
        plain = _render(resume=_resume(), facts=ResumeFacts(park_ordinal=3))
        assert "cw numbered this park" not in plain.split(marker)[1]

    def test_addendum_says_cw_runs_the_stations(self) -> None:
        assert "no sub-session" in _PLAN_CODEX_ADDENDUM
        assert "which cw" in _PLAN_CODEX_ADDENDUM
        assert "runs itself after this turn" in _PLAN_CODEX_ADDENDUM
        assert "do not perform or simulate them" in _PLAN_CODEX_ADDENDUM

    def test_addendum_leaves_state_writes_to_cw(self) -> None:
        for phrase in (
            "event recording",
            "result emission",
            "plan-approval revocation",
        ):
            assert phrase in _PLAN_CODEX_ADDENDUM
        assert "leave them alone" in _PLAN_CODEX_ADDENDUM

    def test_addendum_falls_back_to_cat(self) -> None:
        assert ".claude/cw-context.json" in _PLAN_CODEX_ADDENDUM
        assert "cat the file if jq is absent" in _PLAN_CODEX_ADDENDUM

    def test_resume_section_carries_the_draft_and_the_resume_facts(self) -> None:
        text = _render(
            resume=_resume(),
            facts=ResumeFacts(
                park_ordinal=2, settled_ids=("A1", "R2.P1"), scan_round=1
            ),
        )
        section = text.split(f"BEGIN CW-INJECTED: {RESUME_SECTION}")[1]
        assert "DRAFT-LINE-XYZ" in section
        assert "park ordinal: 2 (settlement item ids: R2.A<n>/R2.P<n>)" in section
        assert "settled items (do not re-raise): A1, R2.P1" in section
        assert "scan round: 1 (cw owns the counter and the cap)" in section
        assert "approval:" not in section

    def test_resume_facts_default_to_a_first_park(self) -> None:
        marker = f"BEGIN CW-INJECTED: {RESUME_SECTION}"
        section = _render(resume=_resume()).split(marker)[1]
        assert "park ordinal: 0 (settlement item ids: bare A<n>/P<n>)" in section
        assert "settled items (do not re-raise): none" in section

    def test_no_resume_section_without_a_draft(self) -> None:
        assert RESUME_SECTION not in _render().split(_PLAN_CODEX_ADDENDUM)[-1]
        # The Bindings block is always present; nothing else is injected.
        assert "CW-INJECTED" not in _render().replace(_BLOCK, "")

    def test_contract_passes_the_denylist(self) -> None:
        text = _render()
        assert not [token for token in CLAUDE_ONLY_DENYLIST if token in text]

    def test_unavailable_docs_are_named_as_deferred(self) -> None:
        for path in (
            ".claude/commands/auto-dev-plan-appendix.md",
            ".claude/commands/auto-dev.md",
        ):
            assert path in _PLAN_CODEX_ADDENDUM
        assert "not available in this turn" in _PLAN_CODEX_ADDENDUM
        assert "cw checks the row approval" in _PLAN_CODEX_ADDENDUM

    def test_an_empty_docs_root_raises_render_error(self, tmp_path: Path) -> None:
        with pytest.raises(RenderError):
            render_plan_prompt(
                ticket_id=_TICKET,
                client_name="acme",
                docs_root=tmp_path,
                resume=None,
                bindings_block=_BLOCK,
                github=True,
            )


class TestTicketText:
    def test_agent_authored_comments_are_kept_verbatim(self) -> None:
        body = f"Our analysis\n\n{AGENT_COMMENT_MARKER}"
        rendered = render_ticket_text(
            "The body", [{"author": {"login": "bot"}, "body": body, "createdAt": "t"}]
        )
        assert AGENT_COMMENT_MARKER in rendered.text
        assert "### Comment by bot at t" in rendered.text

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(f"Our analysis\n\n{AGENT_COMMENT_MARKER}", id="agent-marker"),
            *(
                pytest.param(f"{header}\n\nfindings", id=header.lstrip("# "))
                for header in PIPELINE_FIXED_HEADERS
            ),
            pytest.param(f"Plan\n\n{_PLAN_MARKER}", id="plan-of-record"),
            pytest.param("Plan\n\n<!-- plan-soundness-reviewed", id="soundness-only"),
            pytest.param(
                "This note was written by an agent for the operator.",
                id="self-disclosure",
            ),
        ],
    )
    def test_agent_analysis_comments_carry_the_provenance_label(
        self, body: str
    ) -> None:
        rendered = render_ticket_text(
            "The body", [{"author": {"login": "op"}, "body": body, "createdAt": "t"}]
        )
        assert f"{body.rstrip()}\n\n{AGENT_ANALYSIS_LABEL}\n" in rendered.text

    def test_the_label_is_the_documented_text(self) -> None:
        assert AGENT_ANALYSIS_LABEL == "[agent analysis: not an operator decision]"

    def test_an_operator_comment_carries_no_provenance_label(self) -> None:
        rendered = render_ticket_text(
            "The body",
            [{"author": {"login": "op"}, "body": "adopt parity", "createdAt": "t"}],
        )
        assert "adopt parity" in rendered.text
        assert "agent analysis" not in rendered.text

    def test_the_snapshot_path_labels_the_same_comments(self) -> None:
        comments = [
            make_comment("c1", body="OPERATOR NOTE", author_id="op"),
            make_comment(
                "c2", body=f"AGENT NOTE\n{AGENT_COMMENT_MARKER}", author_id="bot"
            ),
        ]
        text = _snapshot_text(make_snapshot_from(comments)).text
        assert text.count(AGENT_ANALYSIS_LABEL) == 1
        assert text.index("AGENT NOTE") < text.index(AGENT_ANALYSIS_LABEL)
        assert text.index("OPERATOR NOTE") < text.index("AGENT NOTE")

    def test_oldest_comments_are_dropped_first(self) -> None:
        comments = [
            {"author": {"login": "op"}, "body": f"COMMENT-{i} " + "x" * 400}
            for i in range(5)
        ]
        rendered = render_ticket_text("body", comments, cap=1200)
        assert rendered.comments_dropped > 0
        assert "COMMENT-0" not in rendered.text
        assert "COMMENT-4" in rendered.text
        assert "oldest comment(s) omitted by cw" in rendered.text
        assert len(rendered.text) <= 1200

    @pytest.mark.parametrize("cap", [300, 700, 1000, 1500])
    def test_the_cap_holds_for_the_whole_rendered_text(self, cap: int) -> None:
        comments = [
            {"author": {"login": "op"}, "body": f"C{i} " + "x" * 90} for i in range(12)
        ]
        rendered = render_ticket_text("b" * 50, comments, cap=cap)
        assert len(rendered.text) <= cap
        assert rendered.comments_total == 12

    def test_an_oversized_body_is_truncated_within_the_cap(self) -> None:
        rendered = render_ticket_text("y" * 500, [], cap=200)
        assert "[ticket body truncated by cw]" in rendered.text
        assert len(rendered.text) <= 200

    def test_a_body_truncated_after_dropping_every_comment_stays_in_the_cap(
        self,
    ) -> None:
        comments = [{"author": "op", "body": "c" * 100}] * 3
        rendered = render_ticket_text("y" * 500, comments, cap=200)
        assert rendered.comments_dropped == 3
        assert "[3 oldest comment(s) omitted by cw]" in rendered.text
        assert "[ticket body truncated by cw]" in rendered.text
        assert len(rendered.text) <= 200

    def test_a_cap_below_the_framing_yields_the_framing_only(self) -> None:
        rendered = render_ticket_text("y" * 500, [], cap=10)
        assert "[ticket body truncated by cw]" in rendered.text
        assert "yy" not in rendered.text

    def test_the_cap_constant_is_the_default(self) -> None:
        comments = [{"author": "op", "body": "z" * (TICKET_TEXT_MAX_CHARS // 2)}] * 3
        rendered = render_ticket_text("body", comments)
        assert rendered.comments_dropped >= 1
        assert len(rendered.text) <= TICKET_TEXT_MAX_CHARS


class TestTicketTextFromSnapshot:
    """RFC 0019 T2: the snapshot-fed ticket text for IMPL and FINALIZE."""

    def test_renders_the_display_author_never_the_author_id(self) -> None:
        comment = make_comment(
            "c1", body="STEERING", author_id="uid-1234", author="Dana Display"
        )
        snapshot = make_snapshot_from([comment], body="THE BODY")
        text = _snapshot_text(snapshot).text
        assert "THE BODY" in text
        assert "### Comment by Dana Display at 2026-11-18T12:00:00Z" in text
        assert "uid-1234" not in text

    def test_keeps_every_comment_agent_authored_ones_included(self) -> None:
        comments = [
            make_comment("c1", body="OPERATOR NOTE", author_id="op"),
            make_comment("c2", body="AGENT NOTE", author_id="bot", agent_authored=True),
            make_comment("c3", body="CONFLICTED", author_id="x", author_conflict=True),
        ]
        rendered = _snapshot_text(make_snapshot_from(comments))
        assert rendered.comments_total == 3
        assert rendered.comments_dropped == 0
        for body in ("OPERATOR NOTE", "AGENT NOTE", "CONFLICTED"):
            assert body in rendered.text
        order = [rendered.text.index(b) for b in ("OPERATOR NOTE", "AGENT NOTE")]
        assert order == sorted(order)

    def test_a_missing_display_author_renders_unknown(self) -> None:
        comment = make_comment("c1", body="X", author_id=None).model_copy(
            update={"author": None}
        )
        text = _snapshot_text(make_snapshot_from([comment])).text
        assert "### Comment by unknown at" in text

    def test_shares_the_cap_with_render_ticket_text(self) -> None:
        big = "z" * (TICKET_TEXT_MAX_CHARS // 2)
        comments = [make_comment(f"c{n}", body=big) for n in range(3)]
        snapshot = make_snapshot_from(comments, body="body")
        rendered = _snapshot_text(snapshot)
        assert rendered.comments_dropped >= 1
        assert rendered.comments_total == 3
        assert len(rendered.text) <= TICKET_TEXT_MAX_CHARS
        live = render_ticket_text(
            "body",
            [
                {"author": c.author, "created_at": c.created_at, "body": c.body}
                for c in comments
            ],
        )
        assert rendered == live


class TestPrefetch:
    def test_fetches_body_and_comments_through_gh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGhCli().install(monkeypatch)
        fake.reply(
            "issue", "view", _TICKET, "--json", "body", stdout='{"body": "THE BODY"}'
        )
        comments = [{"author": {"login": "op"}, "body": "OPERATOR SAYS"}]
        fake.reply(
            "issue",
            "view",
            _TICKET,
            "--json",
            "comments",
            stdout=json.dumps({"comments": comments}),
        )
        ticket = _prefetch(tmp_path)
        assert ticket is not None
        assert "THE BODY" in ticket.text
        assert "OPERATOR SAYS" in ticket.text
        assert all(record.cwd == tmp_path for record in fake.records)

    def test_body_failure_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        FakeGhCli().install(monkeypatch)
        assert _prefetch(tmp_path) is None

    def test_comments_failure_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGhCli().install(monkeypatch)
        fake.reply("issue", "view", _TICKET, "--json", "body", stdout='{"body": "B"}')
        assert _prefetch(tmp_path) is None


class TestReportedCommentLabels:
    """#4598: the ticket text says which comments cannot approve or waive."""

    _CLAIMED = "IC_kwDORXDxKc8AAAAB5JTa6A"

    def _comments(self) -> list[dict[str, object]]:
        return [
            {"id": "IC_op", "author": "op", "body": "OPERATOR"},
            {"id": self._CLAIMED, "author": "op", "body": "REPORTED"},
            {"id": "IC_ag", "author": "op", "body": f"AGENT\n{AGENT_COMMENT_MARKER}"},
        ]

    def test_a_claimed_comment_carries_the_claimed_label(self) -> None:
        text = render_ticket_text(
            "b", self._comments(), claimed_ids=frozenset({self._CLAIMED, "IC_ag"})
        ).text
        assert text.count(CLAIMED_COMMENT_LABEL) == 1
        assert f"REPORTED\n\n{CLAIMED_COMMENT_LABEL}\n" in text
        assert text.count(AGENT_ANALYSIS_LABEL) == 1

    def test_a_hold_labels_every_comment_not_already_labelled(self) -> None:
        text = render_ticket_text(
            "b", self._comments(), claimed_ids=frozenset({self._CLAIMED}), held=True
        ).text
        assert text.count(HELD_COMMENT_LABEL) == 2
        assert CLAIMED_COMMENT_LABEL not in text
        assert text.count(AGENT_ANALYSIS_LABEL) == 1

    def test_the_snapshot_text_matches_by_id(self) -> None:
        snapshot = make_snapshot_from(
            [make_comment("IC_op"), make_comment(self._CLAIMED, body="REPORTED")]
        )
        text = _snapshot_text(snapshot, claimed=(self._CLAIMED,)).text
        assert f"REPORTED\n\n{CLAIMED_COMMENT_LABEL}\n" in text
        assert text.count(CLAIMED_COMMENT_LABEL) == 1
        assert _snapshot_text(snapshot, held=True).text.count(HELD_COMMENT_LABEL) == 2

    def test_the_prefetched_text_carries_the_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGhCli().install(monkeypatch)
        view = ("issue", "view", _TICKET, "--json")
        fake.reply(*view, "body", stdout='{"body": "B"}')
        fake.reply(*view, "comments", stdout=json.dumps({"comments": self._comments()}))
        claimed = _prefetch(tmp_path, claimed=(self._CLAIMED,))
        assert claimed is not None
        assert claimed.text.count(CLAIMED_COMMENT_LABEL) == 1
        held = _prefetch(tmp_path, held=True)
        assert held is not None
        assert held.text.count(HELD_COMMENT_LABEL) == 2


@pytest.mark.usefixtures("isolated_backend_layers")
def test_the_plan_turn_is_told_a_claimed_comment(
    harness: Callable[..., PlanHarness],
) -> None:
    """#4598: the row's reported ids reach the PLAN prompt."""
    comment_id = "IC_kwDORXDxKc8AAAAB5JTa6A"
    comment = {
        "id": comment_id,
        "author": {"login": "operator"},
        "body": "ship it",
        "createdAt": "2026-11-10T00:00:00Z",
    }
    claim = ClaimedComment(comment_id=comment_id, session_id="s-0", stage=Stage.PLAN)
    h = harness(comments=[comment], task_updates={"posted_comments": [claim]})
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    assert f'- "{comment_id}"' in str(call["stdin"])
    assert "ship it" not in str(call["stdin"])


def _resolutions_section(prompt: str) -> str:
    """The binding pre-flight resolutions section's text."""
    begin = f"=== BEGIN CW-INJECTED: {RESOLUTIONS_SECTION} ==="
    end = f"=== END CW-INJECTED: {RESOLUTIONS_SECTION} ==="
    return prompt.split(begin, 1)[1].split(end, 1)[0]


@pytest.fixture
def linear_run(
    harness: Callable[..., PlanHarness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., PlanHarness]:
    """A PLAN run on Linear, with a recorded snapshot of *comments* when given."""

    def _build(
        comments: list[SnapshotComment] | None,
        *,
        operator_ids: tuple[str, ...] = ("operator",),
        **harness_args: object,
    ) -> PlanHarness:
        h = harness(**harness_args)
        _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
        assert h.client is not None
        bindings = bindings_linear_mcp(operator_ids=operator_ids)
        h.client = h.client.model_copy(update={"bindings": bindings})
        if comments is not None:
            record_snapshot(
                make_snapshot_from(comments, ticket_id=TICKET, client="test")
            )
        return h

    return _build


def _plan_prompt(h: PlanHarness) -> str:
    add_stations(add_turn(h.runner))
    h.run()
    (call,) = h.plan_calls
    return str(call["stdin"])


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_linear_turn_is_given_only_the_comments_that_bind(
    linear_run: Callable[..., PlanHarness],
) -> None:
    claim = ClaimedComment(comment_id="mine", session_id="s-0", stage=Stage.PLAN)
    audit = f"{PLAN_APPROVED_AUDIT_PREFIX}: abc -->"
    h = linear_run(
        [
            make_comment("binds", body=f"{RESOLUTIONS_MARKER}\nR1: BOUND"),
            make_comment("mine", body=f"{RESOLUTIONS_MARKER}\nR1: MINE"),
            make_comment("audit", body=audit),
            make_comment("note", body="OPERATOR NOTE: yes to 1"),
        ],
        task_updates={"posted_comments": [claim]},
    )
    section = _resolutions_section(_plan_prompt(h))
    assert "R1: BOUND" in section
    assert "MINE" not in section
    assert "OPERATOR NOTE" not in section
    assert section.strip().endswith(COMMENTS_GRANT_NOTHING_RULE)


@pytest.mark.usefixtures("isolated_backend_layers")
@pytest.mark.parametrize("operator_ids", [(), ("operator",)], ids=["no-ids", "ids"])
def test_a_linear_turn_gets_any_commenters_resolutions(
    linear_run: Callable[..., PlanHarness], operator_ids: tuple[str, ...]
) -> None:
    body = f"R1: BOUND\n{RESOLUTIONS_MARKER}"
    comment = make_comment("c1", body=body, author_id="stranger")
    h = linear_run([comment], operator_ids=operator_ids)
    prompt = _plan_prompt(h)
    assert _resolutions_section(prompt).strip() == (
        f"{body}\n\n{COMMENTS_GRANT_NOTHING_RULE}"
    )


@pytest.mark.usefixtures("isolated_backend_layers")
@pytest.mark.parametrize("rows", [False, True], ids=["alone", "with-a-row"])
def test_a_linear_turn_with_no_snapshot_still_reads_the_body_itself(
    linear_run: Callable[..., PlanHarness], rows: bool
) -> None:
    resolution = OperatorResolution(
        text="use red",
        recorded_at=datetime(2026, 11, 9, tzinfo=UTC),
        actor="o",
        round=1,
    )
    updates = {"operator_resolutions": [resolution] if rows else []}
    h = linear_run(None, task_updates=updates)
    add_stations(add_turn(h.runner))
    result = h.run()
    unread = (
        "cw could not read a ticket snapshot: no ticket comment binds this turn. The "
        "ticket body's pre-flight resolutions marker section, which you read yourself, "
        "still binds; row entries win where they conflict with it."
    )
    (call,) = h.plan_calls
    section = _resolutions_section(str(call["stdin"])).strip()
    text = f"- Round 1: use red\n\n{unread}" if rows else unread
    assert section == f"{text}\n\n{COMMENTS_GRANT_NOTHING_RULE}"
    assert (
        "preflight-resolutions-unread: no ticket snapshot; no ticket comment binds "
        "this turn; the ticket body's marker section still binds"
    ) in result.friction_highlights


@pytest.mark.usefixtures("isolated_backend_layers")
@pytest.mark.parametrize("operator_ids", [("operator",), ()], ids=["ids", "no-ids"])
def test_a_linear_park_says_what_a_comment_can_do(
    linear_run: Callable[..., PlanHarness],
    operator_ids: tuple[str, ...],
) -> None:
    h = linear_run([make_comment("c1", body="approved")], operator_ids=operator_ids)
    add_stations(
        add_turn(
            h.runner,
            LARGE_PLAN,
            tier="large",
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )
    h.run()
    text = park_text(h)
    assert "No ticket comment approves a plan." in text
    assert _answer_section(text) == _RESOLVE_ONLY


#: The whole answer section of a park, on every tracker, its command aside.
_RESOLVE_ONLY = (
    "Write your answers to a decisions file, numbered as the items above, then run "
    "<command>. It records them on the dev-queue row (no tracker comment needed)."
)
_RESOLVE_COMMAND = re.compile(r"`cw dev-queue resolve [^`]* --file <decisions\.md>`")


def _answer_section(text: str) -> str:
    """The ``How to answer`` text with its resolve command named ``<command>``."""
    section = text.split("### How to answer", 1)[1].split("###", 1)[0]
    return _RESOLVE_COMMAND.sub("<command>", " ".join(section.split()))


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_linear_decision_park_names_its_item_ids(
    linear_run: Callable[..., PlanHarness],
) -> None:
    h = linear_run([])
    add_turn(h.runner, PLAN)
    stations(h, reviewer=[gap_and_decision()])
    assert h.run().status == "ambiguities_pending_resolution"
    assert "in order: `A1`." in park_text(h, "--decision-park")


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_linear_blocked_round_names_only_resolve(
    linear_run: Callable[..., PlanHarness],
) -> None:
    h = linear_run([])
    stub = f"\n## Deferred Premises\n\n- X holds — {DEFERRED_STUB}\n"
    add_stations(
        add_turn(
            h.runner,
            LARGE_PLAN + stub,
            tier="large",
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )
    assert h.run().status == "blocked"
    assert _answer_section(park_text(h)) == _RESOLVE_ONLY


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_github_park_names_only_resolve(
    harness: Callable[..., PlanHarness],
) -> None:
    h = harness()
    add_stations(
        add_turn(
            h.runner,
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )
    h.run()
    assert _answer_section(park_text(h)) == _RESOLVE_ONLY


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_github_park_says_the_body_association_lookup_may_have_failed(
    harness: Callable[..., PlanHarness],
) -> None:
    h = harness()
    snapshot(h, body=f"R1: X\n{RESOLUTIONS_MARKER}", association=None)
    add_stations(
        add_turn(
            h.runner,
            status="ambiguities_pending_resolution",
            ambiguities=[{"question": "Blue or red?"}],
            next_actions=["user_resolve_ambiguities"],
        )
    )
    h.run()
    text = " ".join(park_text(h).split())
    assert "Pre-flight Resolutions section did not bind: no author association" in text
    assert "the lookup may have failed" in text


def _seed_linear_draft(h: PlanHarness, applied: str) -> None:
    path = h.worktree / PLAN_DRAFT_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_leading_block(LeadingBlock(applied=applied)) + PLAN, encoding="utf-8"
    )


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_resumed_linear_draft_with_no_snapshot_is_still_scanned(
    linear_run: Callable[..., PlanHarness],
) -> None:
    """The unrecorded-snapshot park is for GitHub, whose text cw fetches itself."""
    h = linear_run(None)
    _seed_linear_draft(h, "none")
    add_stations(add_turn(h.runner))
    result = h.run()
    assert result.status == "stage_complete"
    assert len(h.plan_calls) == 1
    assert not [r for r in h.gh.records if "view" in r.argv]


@pytest.mark.usefixtures("isolated_backend_layers")
def test_a_linear_settlement_may_name_a_strangers_resolutions_comment(
    linear_run: Callable[..., PlanHarness],
) -> None:
    answer = f"R1: A1 use redis\n{RESOLUTIONS_MARKER}"
    h = linear_run(
        [
            park_comment_raw("p1", "2026-11-01T00:00:00Z"),
            make_comment("c1", body=answer, author_id="stranger"),
        ]
    )
    _seed_linear_draft(h, "comment:c1")
    sentinel = plan_sentinel(ticket_id=TICKET)
    settled = [{"item_id": "A1", "token": "ADOPTED", "source": "c1"}]
    h.runner.add(
        stdin_contains(PLAN_TURN), plan_turn_result(PLAN, sentinel, settlements=settled)
    )
    add_stations(h.runner)
    result = h.run()
    settled_line = "plan-stage item settled: A1 → ADOPTED — round 1"
    assert settled_line in result.friction_highlights
