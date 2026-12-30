"""Tests for ``cw.review_finding_dispositions.parse`` (GitHub #1838, #2498).

The marker renderer, the producer-side ledger builder, and the sentinel-drift
guard. Relocated verbatim from the flat
``tests/test_review_finding_dispositions.py`` when the module became a package
(#2498), 1:1 with the ``parse`` submodule per the CLAUDE.md Testing convention.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

import cw
from cw.review_finding_dispositions import (
    FindingDisposition,
    _disposition_key,
    build_finding_disposition_ledger,
    partition_enforceable_dispositions,
    render_finding_disposition_block,
)
from cw.review_markers import DISPOSITION_SENTINEL
from tests._cli_review_helpers import _marker_records

#: The gh login ``cw review settle`` would record as having settled a finding.
_OPERATOR = "mattwwarren"


def _entry(**overrides: object) -> FindingDisposition:
    """A FindingDisposition shaped the way ``cw review settle`` mints one.

    Carries the full provenance set by default (#2210 round 2): the reader
    applies a record only when it can say which finding, who settled it, when,
    against what code, and why — so a fixture missing any of those would
    silently stop testing suppression at all.
    """
    kwargs: dict[str, object] = {
        "outcome": "REJECTED",
        "rationale": "intentional tradeoff, settled in round 1",
        "recorded_at": "2026-08-16T00:00:00Z",
        "actor": _OPERATOR,
        "reviewed_sha": "abc1234",
        "summary": "Bug here",
    }
    kwargs.update(overrides)
    return FindingDisposition.model_validate(kwargs)


def _key(file: str = "src/cw/foo.py", summary: str = "Bug here") -> str:
    """The real ledger key for ``(file, summary)``.

    Goes through :func:`_disposition_key` rather than hard-coding the shape:
    the key binds a digest of the verbatim summary (#2210 round 3), so a
    hand-typed key is either a legacy digest-less one or a wrong one.
    """
    key = _disposition_key(file, summary)
    assert key is not None
    return key


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------


class TestRenderFindingDispositionBlock:
    def test_round_trips_through_the_marker(self) -> None:
        ledger = {_key(): _entry()}
        rendered = render_finding_disposition_block(ledger)
        assert _marker_records(rendered) == ledger

    def test_embeds_its_own_header(self) -> None:
        rendered = render_finding_disposition_block({_key(): _entry()})
        assert rendered.startswith("## Review Finding Dispositions")

    def test_empty_ledger_renders_nothing(self) -> None:
        assert render_finding_disposition_block({}) == ""


# ---------------------------------------------------------------------------
# build_finding_disposition_ledger (#2210)
# ---------------------------------------------------------------------------


class TestBuildFindingDispositionLedger:
    def test_keys_equal_disposition_key(self) -> None:
        ledger = build_finding_disposition_ledger(
            [("src/cw/foo.py", "Bug here", _entry())]
        )
        assert list(ledger) == [_disposition_key("src/cw/foo.py", "Bug here")]

    def test_unkeyable_file_raises(self) -> None:
        with pytest.raises(ValueError, match="no path to key on"):
            build_finding_disposition_ledger([("N/A", "Bug here", _entry())])

    def test_duplicate_key_resolves_newest_recorded_at_first(self) -> None:
        ledger = build_finding_disposition_ledger(
            [
                (
                    "src/cw/foo.py",
                    "Bug here",
                    _entry(rationale="older", recorded_at="2026-01-01T00:00:00Z"),
                ),
                (
                    "src/cw/foo.py",
                    "Bug here",
                    _entry(rationale="newer", recorded_at="2026-09-01T00:00:00Z"),
                ),
            ]
        )
        assert len(ledger) == 1
        assert next(iter(ledger.values())).rationale == "newer"

    def test_older_duplicate_never_overwrites_a_newer_entry(self) -> None:
        ledger = build_finding_disposition_ledger(
            [
                (
                    "src/cw/foo.py",
                    "Bug here",
                    _entry(rationale="newer", recorded_at="2026-09-01T00:00:00Z"),
                ),
                (
                    "src/cw/foo.py",
                    "Bug here",
                    _entry(rationale="older", recorded_at="2026-01-01T00:00:00Z"),
                ),
            ]
        )
        assert next(iter(ledger.values())).rationale == "newer"

    def test_round_trips_through_the_marker(self) -> None:
        ledger = build_finding_disposition_ledger(
            [("src/cw/foo.py", "Bug here", _entry())]
        )
        rendered = render_finding_disposition_block(ledger)
        assert _marker_records(rendered) == ledger

    def test_a_minted_record_carries_the_digest_its_key_binds(self) -> None:
        # The settle -> marker rendering must keep the binding: the
        # minted record's key ends in the digest of the very summary it stores,
        # and it survives the reader's provenance check (so it is applied).
        ledger = build_finding_disposition_ledger(
            [("src/cw/foo.py", "Bug here", _entry())]
        )
        ((key, entry),) = ledger.items()
        assert key.endswith(hashlib.sha256(entry.summary.encode()).hexdigest())
        enforceable, refused = partition_enforceable_dispositions(
            _marker_records(render_finding_disposition_block(ledger))
        )
        assert enforceable == ledger
        assert refused == []


class TestBuildLedgerRefusesAnInvalidEntry:
    """``cw review settle`` always supplies full provenance; if an entry were
    refused it must raise, exactly like an un-keyable file, never drop it."""

    def test_an_entry_with_a_provenance_gap_raises_naming_the_gaps(self) -> None:
        with pytest.raises(ValueError, match="actor"):
            build_finding_disposition_ledger(
                [("src/cw/foo.py", "Bug here", _entry(actor=""))]
            )

    def test_an_entry_whose_summary_is_not_the_keyed_summary_raises(self) -> None:
        with pytest.raises(ValueError, match="identity"):
            build_finding_disposition_ledger(
                [("src/cw/foo.py", "Bug here", _entry(summary="Something else"))]
            )


def _sentinel_literals_outside_docstrings(tree: ast.AST) -> list[int]:
    """Line numbers of string literals naming the sentinel, docstrings aside."""
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and DISPOSITION_SENTINEL in node.value
        and id(node) not in docstrings
    ]


class TestDispositionSentinelConstant:
    def test_the_sentinel_is_the_wire_grammar_the_marker_uses(self) -> None:
        rendered = render_finding_disposition_block({_key(): _entry()})
        assert f"<!-- {DISPOSITION_SENTINEL}\n" in rendered
        assert rendered.rstrip().endswith(f"{DISPOSITION_SENTINEL} -->")

    def test_no_other_module_spells_the_sentinel_as_a_string_literal(self) -> None:
        """#2210 round 3: the neutraliser keys on this string, so it has ONE spelling.

        The reviewer prompt and the blocking comment both named it inline, a
        second copy nothing would notice drifting. Asserts on the
        SOURCE — behaviour is identical either way, which is the problem — in
        the style of ``test_cli_hook_io``'s constant-drift guard. Docstrings and
        comments naming it in prose are fine; a literal that reaches a prompt
        or a comment body is not, so the only one left is the definition.
        """
        offenders: dict[str, list[int]] = {}
        for path in sorted(Path(cw.__file__).parent.rglob("*.py")):
            lines = _sentinel_literals_outside_docstrings(
                ast.parse(path.read_text(encoding="utf-8"))
            )
            if lines:
                offenders[path.name] = lines
        assert list(offenders) == ["review_markers.py"]
        assert len(offenders["review_markers.py"]) == 1
