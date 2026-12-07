"""Tests for scripts/stage_doc_rule_inventory.py (#4110, RFC 0022 K3)."""

from __future__ import annotations

import copy
import hashlib
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import yaml

from cw.markdown_fence import fence_for
from tests._shared.guard_fences import load_guard_script_module, run_guard_script_cli
from tests._shared.workflow_text import _REPO_ROOT
from tests.test_shipped_doc_ticket_refs_guard import _TICKET_REF, count_ticket_refs

_SCRIPT = _REPO_ROOT / "scripts" / "stage_doc_rule_inventory.py"
_SNAPSHOT_REL = "docs/stage-doc-rule-inventory-2026-12.yaml"
_FINDINGS_REL = "docs/stage-doc-rule-inventory-2026-12.md"

_mod = load_guard_script_module(_SCRIPT, "stage_doc_rule_inventory")

_STAGES = ("plan", "impl", "review", "finalize")
_REF = _mod.load_ticket_ref()
_SNIPPET_LIMIT = 120


def _seg(text: str, stage: str = "plan") -> Any:
    return _mod.segment(text, _REF, stage)


def _real_text(stage: str) -> str:
    text: str = (_REPO_ROOT / _mod.STAGE_FILES[stage]).read_bytes().decode("utf-8")
    return text


def _texts() -> dict[str, str]:
    return {
        stage: f"Rule #{100 + i} for {stage}\n\nplain text\n\n- item #{200 + i}\n"
        for i, stage in enumerate(_STAGES)
    }


def _snap() -> dict[str, Any]:
    snap: dict[str, Any] = _mod.build_snapshot(_texts(), _REF)
    return snap


def _rows(snap: dict[str, Any], stage: str = "plan") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = snap["docs"][stage]["rows"]
    return rows


def _classify(snap: dict[str, Any]) -> dict[str, Any]:
    for stage in _STAGES:
        for row in _rows(snap, stage):
            row["disposition"] = "guidance"
            row["incidental"] = False
    return snap


def _problems(snap: dict[str, Any]) -> list[str]:
    result: list[str] = _mod.validate_snapshot(snap)
    return result


class TestSegmentBlocks:
    def test_blank_lines_separate_and_uncited_blocks_are_not_rows(self) -> None:
        seg = _seg("a #123 one\n\nplain\n\nb #124 two\n")
        assert [r.chars for r in seg.rows] == [len("a #123 one\n"), len("b #124 two\n")]
        assert seg.uncited_chars == len("\n") * 2 + len("plain\n")
        assert [r.kind for r in seg.rows] == ["paragraph", "paragraph"]

    def test_top_level_list_items_split_and_nested_lines_join(self) -> None:
        seg = _seg("- first #101\n  - nested\n  lazy\n- second #102\n")
        assert [(r.start_line, r.end_line) for r in seg.rows] == [(1, 3), (4, 4)]
        assert [r.kind for r in seg.rows] == ["list-item", "list-item"]

    def test_numbered_list_items_split(self) -> None:
        seg = _seg("1. one #101\n2. two #102\n")
        assert len(seg.rows) == 2

    def test_blank_line_ends_a_list_item(self) -> None:
        seg = _seg("- a #101\n\n  second para #102\n")
        assert [r.kind for r in seg.rows] == ["list-item", "paragraph"]

    def test_heading_is_its_own_row(self) -> None:
        seg = _seg("## Title #123\nbody without a ref\n")
        assert [r.kind for r in seg.rows] == ["heading"]
        assert seg.rows[0].chars == len("## Title #123\n")
        assert seg.uncited_chars == len("body without a ref\n")

    def test_fence_is_one_atomic_row_and_counts_refs(self) -> None:
        text = "```\n# not heading #123\n\nmore\n```\n"
        seg = _seg(text)
        assert len(seg.rows) == 1
        row = seg.rows[0]
        assert (row.kind, row.start_line, row.end_line) == ("fence", 1, 5)
        assert row.refs == ["#123"]

    def test_unterminated_fence_swallows_the_rest(self) -> None:
        seg = _seg("```\ncode\n\n- item #123\n")
        assert [(r.kind, r.start_line, r.end_line) for r in seg.rows] == [
            ("fence", 1, 4)
        ]

    def test_strict_tags_are_excluded_and_contract_id_attaches(self) -> None:
        text = (
            "<!-- el: plan.rule-a -->\nRule #123 here\n"
            "<!-- el-begin: plan.r -->\nOther #124\n<!-- el-end: plan.r -->\n"
        )
        seg = _seg(text)
        assert [r.contract_id for r in seg.rows] == ["plan.rule-a", None]
        assert seg.rows[0].chars == len("Rule #123 here\n")
        tags = "<!-- el: plan.rule-a -->\n<!-- el-begin: plan.r -->\n"
        tags += "<!-- el-end: plan.r -->\n"
        assert seg.uncited_chars == len(tags)

    def test_contract_id_does_not_cross_a_blank_line(self) -> None:
        seg = _seg("<!-- el: plan.x -->\n\nRule #123\n")
        assert seg.rows[0].contract_id is None

    def test_non_strict_tag_shaped_line_is_ordinary_text(self) -> None:
        text = "<!-- el: Bad_Id -->\nRule #123\n"
        seg = _seg(text)
        assert len(seg.rows) == 1
        assert seg.rows[0].chars == len(text)
        assert seg.rows[0].contract_id is None

    def test_table_lines_are_one_row_each(self) -> None:
        seg = _seg("| a | #101 |\n| b | #102 |\n")
        assert [r.kind for r in seg.rows] == ["table-row", "table-row"]

    def test_blockquote_lines_form_one_row(self) -> None:
        seg = _seg("> a #101\n> b\n")
        assert [(r.kind, r.start_line, r.end_line) for r in seg.rows] == [
            ("blockquote", 1, 2)
        ]

    @pytest.mark.parametrize(
        "text",
        ["Rule #101\r\n\r\nlast #102", "a\n\nb #101", "", "\n\n", "x #101\r\n"],
    )
    def test_crlf_and_missing_trailing_newline_reconcile(self, text: str) -> None:
        seg = _seg(text)
        assert sum(r.chars for r in seg.rows) + seg.uncited_chars == len(text)
        assert seg.chars == len(text)

    def test_ids_are_deterministic_and_collisions_get_a_suffix(self) -> None:
        seg = _seg("x #101\n\nx #101\n\nx #101\n")
        digest = hashlib.sha256(b"x #101\n").hexdigest()[:8]
        base = f"plan-{digest}"
        assert [r.id for r in seg.rows] == [base, f"{base}-2", f"{base}-3"]
        assert [r.id for r in _seg("x #101\n\nx #101\n\nx #101\n").rows] == [
            r.id for r in seg.rows
        ]
        assert _mod.segment("x #101\n", _REF, "impl").rows[0].id.startswith("impl-")

    def test_id_is_stable_across_line_shifts(self) -> None:
        a = _seg("x #101\n").rows[0].id
        b = _seg("\n\nplain\n\nx #101\n").rows[0].id
        assert a == b

    def test_refs_are_ordered_and_snippet_is_collapsed_and_capped(self) -> None:
        seg = _seg("a #101 b GH-5 /pull/77\n")
        assert seg.rows[0].refs == ["#101", "GH-5", "/pull/77"]
        long_text = "word   #101\n" + "w " * 200
        snippet = _seg(long_text).rows[0].snippet
        assert snippet.startswith("word #101 w w")
        assert len(snippet) <= _SNIPPET_LIMIT
        assert "  " not in snippet

    def test_rfc_paragraph_chars_counts_blank_line_paragraphs(self) -> None:
        text = "a #101\nb\n\nplain\n\n```\nx\n\n#102\n```\n"
        expected = len("a #101\nb\n") + len("```\nx\n\n#102\n```\n")
        assert _mod.rfc_paragraph_chars(text, _REF) == expected


class TestRealDocInvariants:
    @pytest.mark.parametrize("stage", _STAGES)
    def test_partition_is_exact(self, stage: str) -> None:
        text = _real_text(stage)
        seg = _seg(text, stage)
        assert seg.rows
        assert sum(r.chars for r in seg.rows) + seg.uncited_chars == len(text)

    @pytest.mark.parametrize("stage", _STAGES)
    def test_rows_are_ordered_disjoint_and_ids_unique(self, stage: str) -> None:
        rows = _seg(_real_text(stage), stage).rows
        for prev, cur in pairwise(rows):
            assert cur.start_line > prev.end_line
        assert all(r.start_line <= r.end_line for r in rows)
        assert len({r.id for r in rows}) == len(rows)

    @pytest.mark.parametrize("stage", _STAGES)
    def test_every_ref_lands_in_a_row(self, stage: str) -> None:
        text = _real_text(stage)
        rows = _seg(text, stage).rows
        assert sum(len(r.refs) for r in rows) == count_ticket_refs(text)

    def test_ticket_ref_is_the_k2_pattern_object(self) -> None:
        assert _mod.load_ticket_ref() is _TICKET_REF


class TestSnapshot:
    def test_build_snapshot_records_sha_chars_and_rows(self) -> None:
        texts = _texts()
        snap = _snap()
        assert list(snap["docs"]) == list(_STAGES)
        for stage in _STAGES:
            doc = snap["docs"][stage]
            raw = texts[stage].encode("utf-8")
            assert doc["sha256"] == hashlib.sha256(raw).hexdigest()
            assert doc["chars"] == len(texts[stage])
            assert doc["file"] == _mod.STAGE_FILES[stage]
            assert {r["disposition"] for r in doc["rows"]} == {"unclassified"}
        assert _problems(_classify(_snap())) == []

    def test_merge_keeps_dispositions_adds_unclassified_and_reports_removed(
        self,
    ) -> None:
        old = _classify(_snap())
        kept_id = _rows(old)[0]["id"]
        _rows(old)[0]["note"] = "kept"
        dropped = copy.deepcopy(_rows(old)[1])
        dropped["id"] = "plan-deadbeef"
        _rows(old).append(dropped)
        texts = _texts()
        texts["plan"] += "\nbrand new #999\n"
        new = _mod.build_snapshot(texts, _REF)
        merged, removed = _mod.merge_dispositions(new, old)
        by_id = {r["id"]: r for r in _rows(merged)}
        assert by_id[kept_id]["disposition"] == "guidance"
        assert by_id[kept_id]["note"] == "kept"
        assert [r["disposition"] for r in _rows(merged)].count("unclassified") == 1
        assert removed == ["plan-deadbeef"]

    @pytest.mark.parametrize(
        ("mutate", "fragment"),
        [
            (lambda _s: None, "unclassified"),
            (
                lambda s: _rows(_classify(s))[0].update(disposition="bogus"),
                "disposition",
            ),
            (
                lambda s: _rows(_classify(s))[0].update(disposition="enforced"),
                "evidence",
            ),
            (
                lambda s: _rows(_classify(s))[0].update(disposition="obsolete"),
                "reason",
            ),
            (lambda s: _rows(_classify(s))[0].pop("incidental"), "incidental"),
            (
                lambda s: _rows(_classify(s))[0].update(incidental="yes"),
                "incidental",
            ),
            (
                lambda s: s["docs"]["plan"].update(
                    uncited_chars=s["docs"]["plan"]["uncited_chars"] + 1
                ),
                "sum",
            ),
            (
                lambda s: _rows(_classify(s))[1].update(id=_rows(s)[0]["id"]),
                "duplicate id",
            ),
        ],
    )
    def test_validate_rejects(self, mutate: Any, fragment: str) -> None:
        snap = _snap()
        mutate(snap)
        assert any(fragment in p for p in _problems(snap))

    @pytest.mark.parametrize(
        ("evidence", "fragment"),
        [
            ([{"kind": "command", "command": "cw result emit"}], "what"),
            ([{"what": "x", "command": "cw result emit"}], "kind"),
            ([{"kind": "magic", "what": "x"}], "kind"),
            ([{"kind": "command", "what": "x"}], "command"),
            ([{"kind": "script", "what": "x", "path": "src/a.py"}], "path"),
            ([{"kind": "src", "what": "x", "path": "src/cw/a.py"}], "symbol"),
            ([{"kind": "test", "what": "x", "path": "tests/t.py"}], "symbol"),
            (
                [
                    {
                        "kind": "command",
                        "what": "x",
                        "command": "cw result emit",
                        "mode": "other",
                    }
                ],
                "mode",
            ),
            ([], "evidence"),
        ],
    )
    def test_validate_rejects_bad_enforced_evidence(
        self, evidence: list[dict[str, str]], fragment: str
    ) -> None:
        snap = _classify(_snap())
        _rows(snap)[0].update(disposition="enforced", evidence=evidence)
        assert any(fragment in p for p in _problems(snap))

    def test_validate_accepts_complete_rows_and_doc_invoked_mode(self) -> None:
        snap = _classify(_snap())
        entry = {
            "kind": "script",
            "what": "w",
            "path": ".claude/scripts/x.py",
            "mode": "doc-invoked",
        }
        _rows(snap)[0].update(disposition="enforced", evidence=[entry])
        _rows(snap)[1].update(disposition="obsolete", reason="gone in abc123")
        assert _problems(snap) == []

    def test_validate_rejects_unordered_rows(self) -> None:
        snap = _classify(_snap())
        _rows(snap).reverse()
        assert any("order" in p for p in _problems(snap))

    def test_validate_rejects_missing_doc(self) -> None:
        snap = _classify(_snap())
        del snap["docs"]["impl"]
        assert any("impl" in p for p in _problems(snap))


def _tmp_repo(tmp_path: Path) -> Path:
    files = {
        ".claude/scripts/foo.py": "def bar() -> None:\n    pass\n\nLIMIT = 3\n",
        "src/cw/x.py": "class K:\n    def m(self) -> None:\n        pass\n",
        "tests/test_x.py": (
            "class TestA:\n    def test_one(self) -> None:\n        pass\n"
        ),
        ".claude/scripts/run.sh": "echo hi\n",
    }
    for rel, body in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return tmp_path


class TestEvidence:
    @pytest.mark.parametrize(
        "entry",
        [
            {"kind": "script", "path": ".claude/scripts/foo.py", "symbol": "bar"},
            {"kind": "script", "path": ".claude/scripts/foo.py", "symbol": "LIMIT"},
            {"kind": "script", "path": ".claude/scripts/run.sh"},
            {"kind": "src", "path": "src/cw/x.py", "symbol": "K.m"},
            {"kind": "src", "path": "src/cw/x.py", "symbol": "K"},
            {"kind": "test", "path": "tests/test_x.py", "symbol": "test_one"},
            {"kind": "test", "path": "tests/test_x.py", "symbol": "TestA.test_one"},
            {"kind": "command", "command": "cw result emit"},
        ],
    )
    def test_resolves(self, tmp_path: Path, entry: dict[str, str]) -> None:
        full = {**entry, "what": "w"}
        assert _mod.resolve_evidence(full, _tmp_repo(tmp_path)) is None

    @pytest.mark.parametrize(
        "entry",
        [
            {"kind": "script", "path": ".claude/scripts/nope.py"},
            {"kind": "script", "path": ".claude/scripts/foo.py", "symbol": "nope"},
            {"kind": "script", "path": ".claude/scripts/run.sh", "symbol": "x"},
            {"kind": "src", "path": "src/cw/x.py", "symbol": "K.nope"},
            {"kind": "test", "path": "tests/test_x.py", "symbol": "test_two"},
            {"kind": "src", "path": "tests/test_x.py", "symbol": "TestA"},
            {"kind": "command", "command": "cw result nonexistent-subcommand"},
            {"kind": "command", "command": "cw made-up"},
            {"kind": "command", "command": "other result emit"},
        ],
    )
    def test_rejects(self, tmp_path: Path, entry: dict[str, str]) -> None:
        full = {**entry, "what": "w"}
        assert _mod.resolve_evidence(full, _tmp_repo(tmp_path))

    def test_validate_evidence_reports_row_and_entry(self, tmp_path: Path) -> None:
        snap = _classify(_snap())
        bad = {"kind": "src", "what": "w", "path": "src/cw/gone.py", "symbol": "z"}
        _rows(snap)[0].update(disposition="enforced", evidence=[bad])
        problems = _mod.validate_evidence(snap, _tmp_repo(tmp_path))
        assert len(problems) == 1
        assert _rows(snap)[0]["id"] in problems[0]


def _classified_totals_snapshot() -> dict[str, Any]:
    snap = _classify(_snap())
    rows = _rows(snap)
    entry = {"kind": "script", "what": "w", "path": ".claude/scripts/x.py"}
    rows[0].update(
        disposition="enforced",
        evidence=[{**entry, "mode": "doc-invoked"}],
    )
    rows[1].update(disposition="obsolete", reason="gone in abc123")
    rows[1]["incidental"] = True
    return snap


class TestTotalsAndRender:
    def test_totals_are_computed_from_rows(self) -> None:
        snap = _classified_totals_snapshot()
        rows = _rows(snap)
        totals = _mod.compute_totals(snap)["plan"]
        assert totals.rows == len(rows)
        assert totals.chars_by_disposition["enforced"] == rows[0]["chars"]
        assert totals.chars_by_disposition["obsolete"] == rows[1]["chars"]
        assert totals.doc_invoked_enforced_chars == rows[0]["chars"]
        assert totals.uncited_chars == snap["docs"]["plan"]["uncited_chars"]
        assert totals.chars == snap["docs"]["plan"]["chars"]
        grand = _mod.grand_total(_mod.compute_totals(snap))
        assert grand.rows == sum(len(_rows(snap, s)) for s in _STAGES)

    def test_incidental_guidance_chars_counts_only_guidance(self) -> None:
        snap = _classify(_snap())
        _rows(snap)[0]["incidental"] = True
        totals = _mod.compute_totals(snap)["plan"]
        assert totals.incidental_guidance_chars == _rows(snap)[0]["chars"]

    def test_render_is_deterministic_and_ends_with_newline(self) -> None:
        snap = _classified_totals_snapshot()
        first = _mod.render_markdown(snap)
        assert first == _mod.render_markdown(copy.deepcopy(snap))
        assert first.endswith("\n")
        assert not first.endswith("\n\n")
        assert "#4110" in first.splitlines()[0]
        assert _rows(snap)[0]["id"] in first
        assert "gone in abc123" in first
        assert "plan-" in first

    def test_render_ignores_the_yaml_key_order_of_docs(self) -> None:
        snap = _classified_totals_snapshot()
        shuffled = {**snap, "docs": dict(reversed(list(snap["docs"].items())))}
        assert _mod.render_markdown(shuffled) == _mod.render_markdown(snap)

    def test_render_has_no_trailing_spaces_or_html_comments(self) -> None:
        snap = _classified_totals_snapshot()
        _rows(snap)[0]["snippet"] = "a | b `x` <!-- c --> "
        text = _mod.render_markdown(snap)
        assert "<!--" not in text
        assert all(line == line.rstrip() for line in text.splitlines())

    def test_format_snippet_is_safe_in_a_code_span(self) -> None:
        raw = "a | b ``x`` <!-- c  "
        out = _mod.format_snippet(raw)
        fence = fence_for(raw)
        assert out.startswith(fence)
        assert out.endswith(fence)
        assert "|" not in out
        assert "<!--" not in out
        assert not out.endswith(" ")

    def test_summary_table_shows_percentages(self) -> None:
        text = _mod.render_markdown(_classified_totals_snapshot())
        assert "| Doc |" in text
        assert "%" in text
        assert "Total" in text


def _write_repo_docs(repo: Path, texts: dict[str, str]) -> None:
    for stage, text in texts.items():
        path = repo / _mod.STAGE_FILES[stage]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def _run(*args: str) -> int:
    code: int = _mod.main(list(args))
    return code


class TestCli:
    def _extract(self, repo: Path) -> Path:
        snap = repo / "snap.yaml"
        assert _run("extract", "--repo", str(repo), "--snapshot", str(snap)) == 0
        return snap

    def test_extract_validate_render_check_roundtrip(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        _write_repo_docs(repo, _texts())
        snap = self._extract(repo)
        assert _run("validate", "--snapshot", str(snap)) == 1
        assert "unclassified" in capsys.readouterr().out
        data = yaml.safe_load(snap.read_text(encoding="utf-8"))
        snap.write_text(
            yaml.safe_dump(_classify(data), sort_keys=False), encoding="utf-8"
        )
        assert _run("validate", "--snapshot", str(snap)) == 0
        assert _run("validate", "--repo", str(repo), "--snapshot", str(snap)) == 0
        out = tmp_path / "out.md"
        assert _run("render", "--snapshot", str(snap), "--out", str(out)) == 0
        assert out.read_text(encoding="utf-8") == _mod.render_markdown(data)
        assert _run("check", "--repo", str(repo), "--snapshot", str(snap)) == 0

    def test_validate_with_repo_resolves_evidence(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo_docs(repo, _texts())
        snap = self._extract(repo)
        data = _classify(yaml.safe_load(snap.read_text(encoding="utf-8")))
        bad = {"kind": "src", "what": "w", "path": "src/cw/gone.py", "symbol": "z"}
        _rows(data)[0].update(disposition="enforced", evidence=[bad])
        snap.write_text(yaml.safe_dump(data), encoding="utf-8")
        assert _run("validate", "--snapshot", str(snap)) == 0
        assert _run("validate", "--repo", str(repo), "--snapshot", str(snap)) == 1

    def test_check_fails_when_a_live_doc_drifts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        texts = _texts()
        _write_repo_docs(repo, texts)
        snap = self._extract(repo)
        texts["impl"] += "\nnew rule #555\n"
        _write_repo_docs(repo, texts)
        capsys.readouterr()
        assert _run("check", "--repo", str(repo), "--snapshot", str(snap)) == 1
        out = capsys.readouterr().out
        assert "impl" in out
        assert "sha256" in out

    def test_re_extract_keeps_dispositions_and_flags_new_rows(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        texts = _texts()
        _write_repo_docs(repo, texts)
        snap = self._extract(repo)
        data = _classify(yaml.safe_load(snap.read_text(encoding="utf-8")))
        snap.write_text(yaml.safe_dump(data), encoding="utf-8")
        texts["plan"] = "added #777\n\n" + texts["plan"].replace("Rule #100", "x")
        _write_repo_docs(repo, texts)
        capsys.readouterr()
        assert _run("extract", "--repo", str(repo), "--snapshot", str(snap)) == 0
        err = capsys.readouterr().err
        assert "removed" in err
        again = yaml.safe_load(snap.read_text(encoding="utf-8"))
        dispositions = [r["disposition"] for r in _rows(again)]
        assert "unclassified" in dispositions
        assert "guidance" in dispositions

    def test_missing_snapshot_is_a_usage_error(self, tmp_path: Path) -> None:
        assert _run("validate", "--snapshot", str(tmp_path / "none.yaml")) == 2
        assert _run("render", "--snapshot", str(tmp_path / "none.yaml")) == 2
        assert (
            _run("check", "--repo", str(tmp_path), "--snapshot", str(tmp_path / "n"))
            == 2
        )

    def test_extract_with_missing_doc_is_a_usage_error(self, tmp_path: Path) -> None:
        assert _run("extract", "--repo", str(tmp_path), "--snapshot", "x.yaml") == 2

    def test_no_subcommand_is_a_usage_error(self) -> None:
        with pytest.raises(SystemExit) as info:
            _mod.main([])
        assert info.value.code == 2

    def test_runs_outside_pytest_as_a_subprocess(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo_docs(repo, _texts())
        snap = repo / "snap.yaml"
        result = run_guard_script_cli(
            _SCRIPT, ["extract", "--repo", str(repo), "--snapshot", str(snap)]
        )
        assert result.returncode == 0, result.stderr
        assert yaml.safe_load(snap.read_text(encoding="utf-8"))["docs"]


class TestCommittedArtifacts:
    @pytest.fixture(scope="class")
    def snapshot(self) -> dict[str, Any]:
        raw = (_REPO_ROOT / _SNAPSHOT_REL).read_text(encoding="utf-8")
        data: dict[str, Any] = yaml.safe_load(raw)
        return data

    def test_all_four_docs_are_present(self, snapshot: dict[str, Any]) -> None:
        assert list(snapshot["docs"]) == list(_STAGES)

    def test_snapshot_is_valid(self, snapshot: dict[str, Any]) -> None:
        assert _problems(snapshot) == []

    def test_every_row_is_classified(self, snapshot: dict[str, Any]) -> None:
        dispositions = {r["disposition"] for s in _STAGES for r in _rows(snapshot, s)}
        assert dispositions <= {"enforced", "guidance", "obsolete"}

    def test_enforced_rows_carry_evidence(self, snapshot: dict[str, Any]) -> None:
        for stage in _STAGES:
            for row in _rows(snapshot, stage):
                if row["disposition"] == "enforced":
                    assert row["evidence"]

    def test_findings_doc_equals_render_of_snapshot(
        self, snapshot: dict[str, Any]
    ) -> None:
        committed = (_REPO_ROOT / _FINDINGS_REL).read_text(encoding="utf-8")
        assert committed == _mod.render_markdown(snapshot)
