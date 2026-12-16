#!/usr/bin/env python3
"""Offline replay of the Plan Reviewer rule bar over the frozen M0 corpus (#4251).

RFC 0024 P9. ``freeze`` builds a private corpus from the M0 snapshot and the
preserved plan versions. ``replay`` scores the recorded rule assignments and
downstream outcomes and writes the aggregate report. ``check`` re-derives the
report from the private inputs and exits 1 on drift. The script makes no model
call. It never writes outside the paths its caller names.

    uv run python scripts/replay_plan_rule_bar.py freeze --help
    uv run python scripts/replay_plan_rule_bar.py replay --help
    uv run python scripts/replay_plan_rule_bar.py check --help

Exit codes: 0 done (a closed gate is still 0); 1 findings (an unfilled entry,
or report drift in ``check``); 2 usage or input error (a bad value, a digest
mismatch, rule-list drift).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import yaml

from cw._git import is_ancestor, run_git
from cw.atomic import atomic_write_bytes
from cw.codex_plan import draft_body
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_review import (
    ABSENCE_RULE_IDS,
    PLAN_CATEGORIES,
    PLAN_CHECKS,
    PLAN_KINDS,
    PLAN_RULE_LIST_VERSION,
    PLAN_RULES,
    PlanFinding,
    assess_finding,
    render_rule_list,
)
from cw.reconcile import ticket_id_for_session
from cw.usage_flow import MUST_FIX_LINE_PREFIX

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".claude" / "scripts"))

import replay_rule_bar_gate as rule_bar_gate

SCHEMA_VERSION: Final = 2
REPORT_SCHEMA_VERSION: Final = 2
REPO_ROOT: Final = Path(__file__).resolve().parent.parent
PRIVATE_DIR_MODE: Final = 0o700
SHA256_HEX_LEN: Final = 64
GIT_OID_LEN: Final = 40
PRIVATE_FILE_MODE: Final = 0o600
TERMINAL_REASON: Final = "plan_unreviewable"
PAIRING_REASONS: Final = frozenset({"plan_unreviewable", "plan_unsound"})
SHARED_FIELDS: Final = (
    "severity",
    "file",
    "line_start",
    "line_end",
    "summary",
    "consequence",
    "suggested_fix",
    "evidence",
    "confidence",
)
PLAN_ONLY_FIELDS: Final = ("check", "category", "rule_id", "rule_evidence", "kind")
ASSIGNMENT_KEYS: Final = frozenset(
    {
        "assigner",
        "determination",
        "check",
        "category",
        "kind",
        "rule_id",
        "rule_evidence",
        "fit",
        "note",
    }
)
OUTCOME_KEYS: Final = frozenset(
    {"assigner", "material", "handling", "case", "evidence"}
)
EVIDENCE_KEYS: Final = frozenset({"repo", "commit", "code_path", "test_path"})
ASSIGNERS: Final = ("model", "human")
DETERMINATIONS: Final = ("assigned", "undetermined")
FITS: Final = ("real", "spurious", "unknown")
MATERIAL_VALUES: Final = ("material", "not_material", "unknown")
HANDLING_VALUES: Final = (
    "verified",
    rule_bar_gate.HANDLING_DEFERRED,
    "not_handled",
    "unknown",
)
CASE_LABELS: Final = (
    "media_type_grammar",
    "warm_index_after_eviction",
    "stranded_lease_after_failed_admission",
)
VERDICTS: Final = ("kept", "would_downgrade", "not_remapped", "unknown")
REASONS: Final = (
    "ok",
    "missing",
    "unknown",
    "wrong_check",
    "no_evidence",
    "exempt_citation",
    "not_must_fix",
)
MATCHES: Final = ("real", "spurious", "unknown")
STRATA: Final = ("terminal", "earlier_pass")
ORIGINS: Final = ("downgrade", "original")
CANONICAL_BLOCKS: Final = {
    "missing": "canonical_set_missing",
    "incomplete": "canonical_set_incomplete",
}
CANONICAL_REASON: Final = {
    "missing": "Canonical set: missing. The gate is closed for this reason.",
    "incomplete": "Canonical set: incomplete. The gate is closed for this reason.",
    "complete": "Canonical set: complete.",
    "sampled": "Canonical set: complete by attested sample.",
}
CAVEAT: Final = (
    "An absence rule needs no plan and no quote to keep a MUST_FIX, so the "
    "downgrade counts are a lower bound and the recorded `kept` counts lean high."
)


class ReplayInputError(Exception):
    """A usage or input error. Exit 2."""


class ReplayFindingsError(Exception):
    """Unfilled entries, or report drift in ``check``. Exit 1."""


def _input_error(message: str) -> ReplayInputError:
    return ReplayInputError(message)


def _findings_error(message: str) -> ReplayFindingsError:
    return ReplayFindingsError(message)


# --- digests and manifests -------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == SHA256_HEX_LEN
        and all(c in "0123456789abcdef" for c in value)
    )


def _json_bytes(obj: object) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode(
        "utf-8"
    )


def _read_manifest(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, rel = line.partition("  ")
        if not _is_hex64(digest) or not rel:
            _message = f"{path.name}: malformed manifest line"
            raise _input_error(_message)
        entries[rel] = digest
    return entries


def _verify_listed(root: Path, entries: dict[str, str]) -> None:
    for rel, digest in sorted(entries.items()):
        target = root / rel
        if not target.is_file() or _sha256_file(target) != digest:
            _message = f"digest mismatch or missing file: {rel}"
            raise _input_error(_message)


def _verify_manifest(manifest: Path, expected: str) -> dict[str, str]:
    if _sha256_file(manifest) != expected:
        _message = f"{manifest.name}: file digest does not match the expected digest"
        raise _input_error(_message)
    entries = _read_manifest(manifest)
    _verify_listed(manifest.parent, entries)
    return entries


def _plan_files(plan_dir: Path, manifest: Path, listed: dict[str, str]) -> list[Path]:
    """Every file under *plan_dir* must be listed by the plan manifest (recursive)."""
    root = manifest.parent
    files = sorted(p for p in plan_dir.rglob("*") if p.is_file())
    for path in files:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError as exc:
            _message = "--plan-dir is not under the plan manifest directory"
            raise _input_error(_message) from exc
        if rel not in listed:
            _message = f"unlisted file under --plan-dir: {rel}"
            raise _input_error(_message)
    return files


# --- freeze -----------------------------------------------------------------


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _load_sessions(snap: Path) -> list[dict[str, Any]]:
    data = json.loads((snap / "cw" / "sessions.json").read_text(encoding="utf-8"))
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(sessions, list):
        _message = "sessions.json has no sessions array"
        raise _input_error(_message)
    return sessions


def _select(
    sessions: list[dict[str, Any]], selection: dict[str, Any]
) -> list[tuple[dict[str, Any], str]]:
    clients = set(selection["clients"])
    since = _parse_ts(selection["since"])
    until = _parse_ts(selection["until"])
    chosen: list[tuple[dict[str, Any], str]] = []
    for session in sessions:
        if session.get("client") not in clients:
            continue
        ticket = ticket_id_for_session(str(session.get("name") or ""))
        if ticket is None:
            continue
        if since <= _parse_ts(str(session["started_at"])) < until:
            chosen.append((session, ticket))
    return chosen


def _last_result(session: dict[str, Any]) -> dict[str, Any]:
    result = session.get("last_result")
    return result if isinstance(result, dict) else {}


def _blocker(session: dict[str, Any]) -> dict[str, Any]:
    blocker = _last_result(session).get("blocker")
    return blocker if isinstance(blocker, dict) else {}


def _is_terminal(session: dict[str, Any]) -> bool:
    result = _last_result(session)
    return (
        result.get("status") == "blocked"
        and _blocker(session).get("reason") == TERMINAL_REASON
    )


def _pairs(session: dict[str, Any]) -> bool:
    result = _last_result(session)
    fingerprint = result.get("plan_draft_fingerprint")
    if not isinstance(fingerprint, str):
        return False
    return (
        _blocker(session).get("reason") in PAIRING_REASONS
        or result.get("status") == "stage_complete"
    )


def _detail_lines(session: dict[str, Any]) -> int:
    details = _blocker(session).get("details") or ""
    return sum(
        1 for line in str(details).splitlines() if line.startswith(MUST_FIX_LINE_PREFIX)
    )


def _session_docs(
    snap: Path, session_id: str
) -> list[tuple[str, list[dict[str, Any]]]]:
    diag = snap / "cw" / "sessions" / session_id / "diagnostics"
    if not diag.is_dir():
        return []
    docs: list[tuple[str, list[dict[str, Any]]]] = []
    for path in sorted(diag.glob("plan-reviewer-document-*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        findings = doc.get("findings") or []
        docs.append((path.name, list(findings)))
    return docs


def _plan_index(files: list[Path]) -> dict[str, tuple[str, str]]:
    """Map a draft fingerprint to (plan sha256, matched text).

    Both draft variants are tried, so a stamped plan pairs with either form.
    """
    index: dict[str, tuple[str, str]] = {}
    for path in files:
        text = path.read_text(encoding="utf-8")
        body = draft_body(text)
        for variant in (body, body.lstrip("\n")):
            fingerprint = compute_plan_draft_fingerprint(variant)
            index.setdefault(
                fingerprint, (_sha256_bytes(variant.encode("utf-8")), variant)
            )
    return index


def _shipped_set(snap: Path) -> set[tuple[str, str]]:
    shipped: set[tuple[str, str]] = set()
    for inbox in sorted((snap / "cw" / "events").glob("inbox*.jsonl")):
        for line in inbox.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") != "pr.merged":
                continue
            payload = event.get("payload") or {}
            shipped.add((str(payload.get("client")), str(payload.get("ticket_id"))))
    return shipped


def _count_all_findings(snap: Path) -> int:
    total = 0
    for diag in (snap / "cw" / "sessions").glob("*/diagnostics"):
        for path in diag.glob("plan-reviewer-document-*.json"):
            doc = json.loads(path.read_text(encoding="utf-8"))
            total += len(doc.get("findings") or [])
    return total


def _collect(
    snap: Path,
    chosen: list[tuple[dict[str, Any], str]],
    index: dict[str, tuple[str, str]],
    shipped: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    records: list[dict[str, Any]] = []
    plans: dict[str, str] = {}
    for session, ticket in chosen:
        docs = _session_docs(snap, str(session["id"]))
        last = len(docs) - 1
        terminal_count = 0
        for doc_index, (doc_name, findings) in enumerate(docs):
            is_final = doc_index == last
            paired = None
            if is_final and _pairs(session):
                paired = index.get(str(_last_result(session)["plan_draft_fingerprint"]))
            if paired is not None:
                plans[paired[0]] = paired[1]
            for index_no, raw in enumerate(findings):
                severity = raw.get("severity")
                if severity not in ("MUST_FIX", "SHOULD_FIX"):
                    _message = f"session {session['id']}: unexpected severity"
                    raise _input_error(_message)
                terminal = is_final and severity == "MUST_FIX" and _is_terminal(session)
                terminal_count += int(terminal)
                records.append(
                    {
                        "started_at": str(session["started_at"]),
                        "session": str(session["id"]),
                        "stratum": "terminal" if terminal else "earlier_pass",
                        "pass": "final" if is_final else "earlier",
                        "plan": paired[0] if paired is not None else None,
                        "shipped_at_freeze": (str(session.get("client")), ticket)
                        in shipped,
                        "source": {
                            "session": str(session["id"]),
                            "document": doc_name,
                            "index": index_no,
                        },
                        "finding": {field: raw.get(field) for field in SHARED_FIELDS},
                    }
                )
        if terminal_count != _detail_lines(session):
            _message = (
                f"session {session['id']}: terminal count differs from the MUST_FIX "
                "lines"
            )
            raise _input_error(_message)
    return records, plans


def _ordered(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        records,
        key=lambda r: (
            _parse_ts(r["started_at"]),
            r["source"]["session"],
            r["source"]["document"],
            r["source"]["index"],
        ),
    )
    out: list[dict[str, Any]] = []
    for number, record in enumerate(ordered, start=1):
        out.append(
            {
                "key": f"f{number:04d}",
                **{k: v for k, v in record.items() if k != "started_at"},
            }
        )
    return out


def _assignment_skeleton(key: str) -> dict[str, Any]:
    del key
    return {field: None for field in ASSIGNMENT_KEYS if field != "assigner"} | {
        "assigner": "model"
    }


def _outcome_skeleton() -> dict[str, Any]:
    return {
        "assigner": "model",
        "material": None,
        "handling": None,
        "case": None,
        "evidence": None,
    }


def _write_private(path: Path, data: bytes) -> None:
    atomic_write_bytes(path, data, mode=PRIVATE_FILE_MODE)


def _guard_out(out: Path) -> Path:
    resolved = out.resolve()
    if resolved.exists():
        if not resolved.is_dir():
            _message = "--out exists and is not a directory"
            raise _input_error(_message)
        if any(resolved.iterdir()):
            _message = (
                "--out is not empty; a filled private directory is never regenerated"
            )
            raise _input_error(_message)
    try:
        relative = resolved.relative_to(REPO_ROOT)
    except ValueError:
        return resolved
    if relative.parts[:1] != (".cw",):
        _message = "--out is under the repository root outside .cw/"
        raise _input_error(_message)
    return resolved


def _cmd_freeze(args: argparse.Namespace) -> int:
    out = _guard_out(Path(args.out))
    snap = Path(args.snapshot)
    _verify_manifest(snap / "MANIFEST.sha256", args.manifest_sha256)
    plan_manifest = Path(args.plan_manifest)
    listed = _verify_manifest(plan_manifest, args.plan_manifest_sha256)
    plan_files = _plan_files(Path(args.plan_dir), plan_manifest, listed)
    selection = json.loads((snap / "selection.json").read_text(encoding="utf-8"))
    chosen = _select(_load_sessions(snap), selection)
    index = _plan_index(plan_files)
    records, plans = _collect(snap, chosen, index, _shipped_set(snap))
    ordered = _ordered(records)
    excluded = _count_all_findings(snap) - len(records)
    corpus = {
        "schema_version": SCHEMA_VERSION,
        "m0_manifest_sha256": _sha256_file(snap / "MANIFEST.sha256"),
        "plan_manifest_sha256": args.plan_manifest_sha256,
        "rule_list_version": PLAN_RULE_LIST_VERSION,
        "rule_list_sha256": _sha256_bytes(render_rule_list("codex").encode("utf-8")),
        "excluded_findings": excluded,
        "findings": ordered,
    }
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(PRIVATE_DIR_MODE)
    (out / "plans").mkdir(exist_ok=True)
    (out / "plans").chmod(PRIVATE_DIR_MODE)
    for digest, text in plans.items():
        _write_private(out / "plans" / f"{digest}.md", text.encode("utf-8"))
    _write_private(out / "corpus.json", _json_bytes(corpus))
    _write_manifest(out)
    manifest_digest = _sha256_file(out / "MANIFEST.sha256")
    must = [r["key"] for r in ordered if r["finding"]["severity"] == "MUST_FIX"]
    keys = [r["key"] for r in ordered]
    assignments = {
        "schema_version": SCHEMA_VERSION,
        "rule_list_version": PLAN_RULE_LIST_VERSION,
        "inputs_manifest_sha256": manifest_digest,
        "entries": {k: _assignment_skeleton(k) for k in must},
    }
    outcomes = {
        "schema_version": SCHEMA_VERSION,
        "inputs_manifest_sha256": manifest_digest,
        "entries": {k: _outcome_skeleton() for k in keys},
    }
    _write_private(
        out / "assignments.yaml",
        yaml.safe_dump(assignments, sort_keys=True).encode("utf-8"),
    )
    _write_private(
        out / "outcomes.yaml", yaml.safe_dump(outcomes, sort_keys=True).encode("utf-8")
    )
    print(
        f"frozen {len(ordered)} findings ({len(must)} MUST_FIX), {len(plans)} plans, "
        f"{excluded} excluded"
    )
    return 0


def _write_manifest(root: Path) -> None:
    rels = ["corpus.json"] + [
        f"plans/{p.name}" for p in sorted((root / "plans").glob("*.md"))
    ]
    lines = [f"{_sha256_file(root / rel)}  {rel}" for rel in rels]
    _write_private(root / "MANIFEST.sha256", ("\n".join(lines) + "\n").encode("utf-8"))


# --- inputs: load, validate -------------------------------------------------


@dataclass(frozen=True)
class Inputs:
    corpus: dict[str, Any]
    assignments: dict[str, dict[str, Any]]
    outcomes: dict[str, dict[str, Any]]
    manifest_digest: str
    assignments_digest: str
    outcomes_digest: str
    root: Path
    attestation: dict[str, Any] | None


def _mapping(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _message = f"{what}: expected a mapping"
        raise _input_error(_message)
    return value


def _exact(row: dict[str, Any], keys: frozenset[str], what: str) -> None:
    if "base_ref" in row:
        _message = (
            f"{what}: base_ref is not an input; the base is derived from the clone"
        )
        raise _input_error(_message)
    if set(row) != keys:
        extra = sorted(set(row) - keys)
        missing = sorted(keys - set(row))
        _message = f"{what}: unexpected keys {extra}, missing keys {missing}"
        raise _input_error(_message)


def _check_assignment(key: str, entry: object) -> bool:
    """Validate one assignment. Return False for an unfilled skeleton entry."""
    row = _mapping(entry, f"assignment {key}")
    for field in ("rule_id", "rule_evidence", "fit"):
        row.setdefault(field, None)
    _exact(row, ASSIGNMENT_KEYS, f"assignment {key}")
    if row["assigner"] not in ASSIGNERS:
        _message = f"assignment {key}: assigner missing or invalid"
        raise _input_error(_message)
    if row["determination"] is None:
        return False
    if row["determination"] not in DETERMINATIONS:
        _message = f"assignment {key}: determination must be assigned or undetermined"
        raise _input_error(_message)
    if row["note"] is not None and not isinstance(row["note"], str):
        _message = f"assignment {key}: note must be a string or null"
        raise _input_error(_message)
    if row["determination"] == "undetermined":
        for field in ("check", "category", "kind", "rule_id", "rule_evidence", "fit"):
            if row[field] is not None:
                _message = f"assignment {key}: {field} must be null when undetermined"
                raise _input_error(_message)
        return True
    if row["check"] not in PLAN_CHECKS:
        _message = f"assignment {key}: check must be a quoted string from PLAN_CHECKS"
        raise _input_error(_message)
    if row["category"] not in PLAN_CATEGORIES:
        _message = f"assignment {key}: category not in PLAN_CATEGORIES"
        raise _input_error(_message)
    if row["kind"] not in PLAN_KINDS:
        _message = f"assignment {key}: kind not in PLAN_KINDS"
        raise _input_error(_message)
    _check_rule(key, row)
    return True


def _check_rule(key: str, row: dict[str, Any]) -> None:
    """Normalize unknown rules, then validate any remaining rule fields."""
    rule = row["rule_id"]
    if rule is None:
        row["rule_evidence"] = row["fit"] = None
        return
    if not isinstance(rule, str):
        _message = f"assignment {key}: rule_id must be a string or null"
        raise _input_error(_message)
    if rule not in PLAN_RULES:
        # D-P5: an unknown id is a downgrade. It is kept so that the report
        # counts it as `unknown`, apart from `missing`, and a typo shows.
        row["rule_evidence"] = row["fit"] = None
        return
    if row["rule_evidence"] is not None and not isinstance(row["rule_evidence"], str):
        _message = f"assignment {key}: rule_evidence must be a string or null"
        raise _input_error(_message)
    if row["fit"] not in FITS:
        _message = f"assignment {key}: fit is required with a rule_id"
        raise _input_error(_message)


def _check_evidence(key: str, evidence: object) -> dict[str, Any]:
    row = _mapping(evidence, f"outcome {key} evidence")
    _exact(row, EVIDENCE_KEYS, f"outcome {key} evidence")
    if not all(isinstance(row[k], str) for k in ("repo", "code_path", "test_path")):
        _message = (
            f"outcome {key}: evidence repo, code_path and test_path must be strings"
        )
        raise _input_error(_message)
    commit = row["commit"]
    if not (
        isinstance(commit, str)
        and len(commit) == GIT_OID_LEN
        and all(c in "0123456789abcdef" for c in commit)
    ):
        _message = f"outcome {key}: evidence commit must be a full 40-hex object name"
        raise _input_error(_message)
    return row


def _check_deferral(key: str, evidence: object) -> None:
    """Validate the ``{ticket: {number, state}}`` evidence of a deferred outcome."""
    row = _mapping(evidence, f"outcome {key} evidence")
    _exact(row, rule_bar_gate.DEFERRAL_KEYS, f"outcome {key} evidence")
    ticket = _mapping(row["ticket"], f"outcome {key} evidence ticket")
    _exact(ticket, rule_bar_gate.TICKET_KEYS, f"outcome {key} evidence ticket")
    problem = rule_bar_gate.ticket_problem(ticket)
    if problem is not None:
        _message = f"outcome {key}: {problem}"
        raise _input_error(_message)


def _base_ref(repo: Path) -> str | None:
    done = run_git(
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        cwd=repo,
        capture_output=True,
    )
    ref = done.stdout.strip() if done.returncode == 0 else ""
    return ref if ref.startswith("refs/remotes/origin/") else None


def _evidence_resolves(evidence: dict[str, Any] | None) -> bool:
    if evidence is None:
        return False
    repo = Path(str(evidence["repo"]))
    commit = str(evidence["commit"])
    try:
        base = _base_ref(repo)
        if base is None:
            return False
        for path in (str(evidence["code_path"]), str(evidence["test_path"])):
            if (
                run_git(["cat-file", "-e", f"{commit}:{path}"], cwd=repo).returncode
                != 0
            ):
                return False
        return is_ancestor(repo, commit, base) is True
    except OSError:
        return False


def _check_outcome(key: str, entry: object, shipped: bool) -> bool:
    """Validate one outcome. Return False for an unfilled skeleton entry."""
    row = _mapping(entry, f"outcome {key}")
    _exact(row, OUTCOME_KEYS, f"outcome {key}")
    if row["assigner"] not in ASSIGNERS:
        _message = f"outcome {key}: assigner missing or invalid"
        raise _input_error(_message)
    if row["material"] is None or row["handling"] is None:
        return False
    if row["material"] not in MATERIAL_VALUES:
        _message = f"outcome {key}: material must be material, not_material or unknown"
        raise _input_error(_message)
    if row["handling"] not in HANDLING_VALUES:
        _message = (
            f"outcome {key}: handling must be verified, deferred, not_handled or "
            "unknown"
        )
        raise _input_error(_message)
    if row["case"] is not None and row["case"] not in CASE_LABELS:
        _message = f"outcome {key}: unknown case label"
        raise _input_error(_message)
    if row["handling"] == rule_bar_gate.HANDLING_DEFERRED:
        _check_deferral(key, row["evidence"])
        return True
    evidence = (
        None if row["evidence"] is None else _check_evidence(key, row["evidence"])
    )
    if row["handling"] == "verified" and evidence is None:
        _message = f"outcome {key}: verified without evidence"
        raise _input_error(_message)
    if (
        row["handling"] == "not_handled"
        and not shipped
        and not _evidence_resolves(evidence)
    ):
        _message = f"outcome {key}: not_handled on unshipped work"
        raise _input_error(_message)
    return True


def _load_inputs(root: Path) -> Inputs:
    if not root.is_dir():
        _message = "--inputs is not a directory"
        raise _input_error(_message)
    manifest = root / "MANIFEST.sha256"
    manifest_digest = _sha256_file(manifest)
    entries = _read_manifest(manifest)
    if "corpus.json" not in entries:
        _message = "input manifest does not list corpus.json"
        raise _input_error(_message)
    _verify_listed(root, entries)
    for path in sorted((root / "plans").glob("*.md")):
        if f"plans/{path.name}" not in entries:
            _message = f"unlisted plan file: plans/{path.name}"
            raise _input_error(_message)
    corpus = json.loads((root / "corpus.json").read_text(encoding="utf-8"))
    if corpus.get("rule_list_version") != PLAN_RULE_LIST_VERSION or corpus.get(
        "rule_list_sha256"
    ) != _sha256_bytes(render_rule_list("codex").encode("utf-8")):
        _message = (
            "rule-list drift: the frozen corpus was built from a different rule list"
        )
        raise _input_error(_message)
    a_bytes = (root / "assignments.yaml").read_bytes()
    o_bytes = (root / "outcomes.yaml").read_bytes()
    assignments_doc = _mapping(yaml.safe_load(a_bytes), "assignments.yaml")
    outcomes_doc = _mapping(yaml.safe_load(o_bytes), "outcomes.yaml")
    assignments = _assignment_map(assignments_doc, corpus, manifest_digest)
    outcomes = _outcome_map(outcomes_doc, corpus, manifest_digest)
    expected: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "inputs_manifest_sha256": manifest_digest,
        "assignments_sha256": _sha256_bytes(a_bytes),
        "outcomes_sha256": _sha256_bytes(o_bytes),
    }
    try:
        attestation = rule_bar_gate.load_attestation(
            root, expected, {r["key"] for r in corpus["findings"]}
        )
    except ValueError as exc:
        raise _input_error(str(exc)) from exc
    return Inputs(
        corpus=corpus,
        assignments=assignments,
        outcomes=outcomes,
        manifest_digest=manifest_digest,
        assignments_digest=_sha256_bytes(a_bytes),
        outcomes_digest=_sha256_bytes(o_bytes),
        root=root,
        attestation=attestation,
    )


def _assignment_map(
    doc: dict[str, Any], corpus: dict[str, Any], manifest_digest: str
) -> dict[str, dict[str, Any]]:
    _exact(
        doc,
        frozenset(
            {"schema_version", "rule_list_version", "inputs_manifest_sha256", "entries"}
        ),
        "assignments.yaml",
    )
    if (
        doc["schema_version"] != SCHEMA_VERSION
        or doc["rule_list_version"] != corpus["rule_list_version"]
    ):
        _message = (
            "assignments.yaml: schema_version or rule_list_version does not match the "
            "corpus"
        )
        raise _input_error(_message)
    if doc["inputs_manifest_sha256"] != manifest_digest:
        _message = (
            "assignments.yaml: inputs_manifest_sha256 does not match the corpus "
            "manifest"
        )
        raise _input_error(_message)
    entries = _mapping(doc["entries"], "assignments.yaml entries")
    must = {
        r["key"] for r in corpus["findings"] if r["finding"]["severity"] == "MUST_FIX"
    }
    if set(entries) != must:
        _message = "assignments.yaml: entries must be exactly the corpus MUST_FIX keys"
        raise _input_error(_message)
    unfilled = [k for k in sorted(entries) if not _check_assignment(k, entries[k])]
    if unfilled:
        _message = f"unfilled assignments: {len(unfilled)} of {len(entries)}"
        raise _findings_error(_message)
    return {k: entries[k] for k in entries}


def _outcome_map(
    doc: dict[str, Any], corpus: dict[str, Any], manifest_digest: str
) -> dict[str, dict[str, Any]]:
    _exact(
        doc,
        frozenset({"schema_version", "inputs_manifest_sha256", "entries"}),
        "outcomes.yaml",
    )
    if (
        doc["schema_version"] != SCHEMA_VERSION
        or doc["inputs_manifest_sha256"] != manifest_digest
    ):
        _message = (
            "outcomes.yaml: schema_version or inputs_manifest_sha256 does not match"
        )
        raise _input_error(_message)
    entries = _mapping(doc["entries"], "outcomes.yaml entries")
    shipped = {r["key"]: bool(r["shipped_at_freeze"]) for r in corpus["findings"]}
    if set(entries) != set(shipped):
        _message = "outcomes.yaml: entries must be exactly the corpus keys"
        raise _input_error(_message)
    unfilled = [
        k for k in sorted(entries) if not _check_outcome(k, entries[k], shipped[k])
    ]
    if unfilled:
        _message = f"unfilled outcomes: {len(unfilled)} of {len(entries)}"
        raise _findings_error(_message)
    return {k: entries[k] for k in entries}


# --- classify and aggregate ------------------------------------------------


@dataclass(frozen=True)
class Row:
    stratum: str
    doc_phase: str
    severity: str
    plan: str | None
    shipped: bool
    verdict: str
    reason: str | None
    rule_id: str | None
    fit: str | None
    case: str | None
    material: str
    handling: str
    origin: str | None
    evidence_unresolved: bool
    deferral_handled: bool = False

    @property
    def flagged(self) -> bool:
        return (
            self.origin is not None
            and self.shipped
            and self.material in ("material", "unknown")
            and self.handling != "verified"
            and not self.deferral_handled
        )


def _verdict(
    severity: str,
    shared: dict[str, Any],
    assignment: dict[str, Any],
    plan_text: str | None,
) -> tuple[str, str | None, str | None]:
    """Return (verdict, reason, rule_id). The script holds no copy of the bar."""
    rule = assignment.get("rule_id")
    if severity == "SHOULD_FIX":
        empty = PlanFinding.model_validate(
            {**shared, **dict.fromkeys(PLAN_ONLY_FIELDS)}
        )
        return "not_remapped", assess_finding(empty, "").reason, None
    if assignment["determination"] == "undetermined":
        return "unknown", None, None
    finding = PlanFinding.model_validate(
        {**shared, **{f: assignment[f] for f in PLAN_ONLY_FIELDS}}
    )
    assessment = assess_finding(finding, plan_text or "")
    if (
        assessment.reason == "no_evidence"
        and rule not in ABSENCE_RULE_IDS
        and plan_text is None
    ):
        return "unknown", None, rule
    if assessment.downgraded:
        return "would_downgrade", assessment.reason, rule
    if assessment.reason in ("ok", "exempt_citation"):
        return "kept", assessment.reason, rule
    return "not_remapped", assessment.reason, rule


def _row(record: dict[str, Any], inputs: Inputs, plans: dict[str, str]) -> Row:
    key = record["key"]
    severity = record["finding"]["severity"]
    assignment = inputs.assignments.get(key, {"determination": None})
    outcome = inputs.outcomes[key]
    plan_text = plans[record["plan"]] if record["plan"] is not None else None
    verdict, reason, rule = _verdict(severity, record["finding"], assignment, plan_text)
    origin: str | None = None
    if severity == "MUST_FIX" and verdict in ("would_downgrade", "unknown"):
        origin = "downgrade"
    elif severity == "SHOULD_FIX":
        origin = "original"
    handling = outcome["handling"]
    unresolved = False
    if handling == "verified":
        resolved = _evidence_resolves(outcome["evidence"])
        unresolved = not resolved
        handling = "verified" if resolved else "unknown"
    fit = assignment.get("fit") if verdict == "kept" and rule is not None else None
    return Row(
        stratum=record["stratum"],
        doc_phase=record["pass"],
        severity=severity,
        plan=record["plan"],
        shipped=record["shipped_at_freeze"],
        verdict=verdict,
        reason=reason,
        rule_id=rule,
        fit=fit,
        case=outcome["case"],
        material=outcome["material"],
        handling=handling,
        origin=origin,
        evidence_unresolved=unresolved,
        deferral_handled=handling == rule_bar_gate.HANDLING_DEFERRED
        and rule_bar_gate.deferral_handled(outcome["evidence"]),
    )


def _count(values: list[str], domain: tuple[str, ...]) -> dict[str, int]:
    return {v: sum(1 for x in values if x == v) for v in domain}


def _stratum_block(rows: list[Row], stratum: str, basis: str) -> dict[str, Any]:
    sel = [r for r in rows if r.stratum == stratum]
    scored = [r for r in sel if r.verdict != "unknown"]
    matched = [
        r
        for r in sel
        if r.verdict == "kept" and r.rule_id is not None and r.fit is not None
    ]
    rule_ids: dict[str, int] = {}
    for r in matched:
        rule_ids[str(r.rule_id)] = rule_ids.get(str(r.rule_id), 0) + 1
    return {
        "findings": len(sel),
        "must_fix": sum(1 for r in sel if r.severity == "MUST_FIX"),
        "should_fix": sum(1 for r in sel if r.severity == "SHOULD_FIX"),
        "plan_version": {
            "paired": sum(1 for r in sel if r.plan),
            "unavailable": sum(1 for r in sel if not r.plan),
        },
        "pass": {
            "earlier": sum(1 for r in sel if r.doc_phase == "earlier"),
            "final": sum(1 for r in sel if r.doc_phase == "final"),
        },
        "shipped_at_freeze": {
            "shipped": sum(1 for r in sel if r.shipped),
            "unshipped": sum(1 for r in sel if not r.shipped),
        },
        "scored": {
            "basis": basis,
            "verdicts": _count([r.verdict for r in sel], VERDICTS),
            "reasons": _count([str(r.reason) for r in scored], REASONS),
            "matches": _count([str(r.fit) for r in matched], MATCHES),
            "rule_ids": dict(sorted(rule_ids.items())),
        },
    }


def _obligation_block(rows: list[Row], origin: str) -> dict[str, Any]:
    obl = [r for r in rows if r.origin == origin]
    return {
        "total": len(obl),
        "material": _count([r.material for r in obl], MATERIAL_VALUES),
        "handling": _count([r.handling for r in obl], HANDLING_VALUES),
        "flagged": sum(1 for r in obl if r.flagged),
        "evidence_unresolved": sum(1 for r in obl if r.evidence_unresolved),
        "unshipped": sum(1 for r in obl if not r.shipped),
    }


def _case_block(rows: list[Row], label: str, basis: str) -> dict[str, Any]:
    sel = [r for r in rows if r.case == label]
    obl = [r for r in sel if r.origin is not None]
    return {
        "label": label,
        "basis": basis,
        "findings": len(sel),
        "obligations": len(obl),
        "verdicts": _count([r.verdict for r in sel], VERDICTS),
        "material": _count([r.material for r in sel], MATERIAL_VALUES),
        "handling": _count([r.handling for r in sel], HANDLING_VALUES),
        "flagged": sum(1 for r in obl if r.flagged),
    }


def _basis(
    assignments: dict[str, dict[str, Any]], outcomes: dict[str, dict[str, Any]]
) -> str:
    labels = {e["assigner"] for e in assignments.values()} | {
        e["assigner"] for e in outcomes.values()
    }
    if labels == {"model"}:
        return "model"
    if labels == {"human"}:
        return "human"
    return "mixed"


def build_report(inputs: Inputs) -> dict[str, Any]:
    """Score the frozen corpus with the recorded set. Pure; no output."""
    plans_dir = inputs.root / "plans"
    plans = {
        p.stem: p.read_text(encoding="utf-8") for p in sorted(plans_dir.glob("*.md"))
    }
    rows = [_row(record, inputs, plans) for record in inputs.corpus["findings"]]
    basis = _basis(inputs.assignments, inputs.outcomes)
    canonical = rule_bar_gate.canonical_block(
        [e["assigner"] for e in inputs.assignments.values()],
        [e["assigner"] for e in inputs.outcomes.values()],
        inputs.attestation,
    )
    cases = [_case_block(rows, label, basis) for label in CASE_LABELS]
    blocking = sorted(
        {CANONICAL_BLOCKS[canonical["status"]]}
        if canonical["status"] in CANONICAL_BLOCKS
        else set()
    )
    if any(r.flagged for r in rows):
        blocking.append("material_obligation_unverified")
    if any(c["findings"] == 0 for c in cases):
        blocking.append("named_case_missing")
    blocking = sorted(set(blocking))
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "rule_list_version": inputs.corpus["rule_list_version"],
        "rule_list_sha256": inputs.corpus["rule_list_sha256"],
        "m0_manifest_sha256": inputs.corpus["m0_manifest_sha256"],
        "plan_manifest_sha256": inputs.corpus["plan_manifest_sha256"],
        "inputs_manifest_sha256": inputs.manifest_digest,
        "assignments_sha256": inputs.assignments_digest,
        "outcomes_sha256": inputs.outcomes_digest,
        "basis": basis,
        "experiment": basis != "human",
        "excluded_findings": inputs.corpus["excluded_findings"],
        "canonical": canonical,
        "strata": {s: _stratum_block(rows, s, basis) for s in STRATA},
        "obligations": {"basis": basis, "flagged_shipped": sum(r.flagged for r in rows)}
        | {o: _obligation_block(rows, o) for o in ORIGINS},
        "cases": cases,
        "gate": {"basis": basis, "ready": not blocking, "blocking": blocking},
    }


# --- render -----------------------------------------------------------------


def _table(headers: list[str], rows: list[list[object]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines.extend("| " + " | ".join(str(c) for c in row) + " |" for row in rows)
    return lines


def render_md(report: dict[str, Any]) -> str:
    """Render the report from its JSON alone. Every derived line carries the basis."""
    basis = report["basis"]
    canon = report["canonical"]
    lines = [
        "# RFC 0024 P9: offline replay of the plan rule bar",
        "",
        "Generated by `scripts/replay_plan_rule_bar.py replay`. Do not edit; render "
        f"again. Basis: `{basis}`.",
        "",
        "## Method",
        "",
        "The recorded set is scored once against the frozen corpus of the M0 "
        "snapshot. Stratum "
        "`terminal` is a MUST_FIX in the last reviewer document of a session blocked "
        "as "
        "`plan_unreviewable`; every other finding of a selected session is "
        "`earlier_pass`. A "
        "finding is an obligation when it is a downgrade (MUST_FIX scored "
        "`would_downgrade` or "
        "`unknown`) or an original (SHOULD_FIX). Handling is `verified` only when the "
        "recorded "
        "evidence resolves in the local clone against its `origin/HEAD` base.",
        "",
        f"## Gate (basis: `{basis}`)",
        "",
        f"- Ready: {str(report['gate']['ready']).lower()} (basis: `{basis}`)",
        f"- Blocking: {', '.join(report['gate']['blocking']) or 'none'} (basis: "
        f"`{basis}`)",
        f"- {CANONICAL_REASON[canon['status']]} (basis: `{basis}`)",
        f"- Canonical required and human: assignments {canon['assignments_required']} "
        "/ "
        f"{canon['assignments_human']}, outcomes {canon['outcomes_required']} / "
        f"{canon['outcomes_human']} (basis: `{basis}`)",
        *rule_bar_gate.gate_md_lines(report),
        "",
        "## Strata",
        "",
    ]
    for name in STRATA:
        block = report["strata"][name]
        sc = block["scored"]
        lines.append(f"### {name} (basis: `{basis}`)")
        lines.append("")
        lines.extend(
            _table(
                ["Verdict", f"Count (basis: {basis})"],
                [[v, sc["verdicts"][v]] for v in VERDICTS],
            )
        )
        lines.append("")
        lines.append(
            f"Findings {block['findings']} (must_fix {block['must_fix']}, should_fix "
            f"{block['should_fix']}); "
            f"paired {block['plan_version']['paired']}, unavailable "
            f"{block['plan_version']['unavailable']}; "
            f"shipped {block['shipped_at_freeze']['shipped']}, unshipped "
            f"{block['shipped_at_freeze']['unshipped']} "
            f"(basis: `{basis}`)."
        )
        lines.append(
            f"Matches real {sc['matches']['real']}, "
            f"spurious {sc['matches']['spurious']}, "
            ""
            f"unknown {sc['matches']['unknown']} (basis: `{basis}`)."
        )
        lines.append("")
    lines += ["## Obligations", ""]
    for origin in ORIGINS:
        block = report["obligations"][origin]
        lines.append(
            f"- {origin} (basis: `{basis}`): total {block['total']}, flagged "
            f"{block['flagged']}, "
            f"verified {block['handling']['verified']}, not_handled "
            f"{block['handling']['not_handled']}, "
            f"unknown {block['handling']['unknown']}, evidence_unresolved "
            f"{block['evidence_unresolved']}, "
            f"unshipped {block['unshipped']}."
        )
    lines += rule_bar_gate.obligation_md_lines(report)
    lines += ["", "## Cases", ""]
    lines.extend(
        _table(
            ["Case", f"Findings (basis: {basis})", "Obligations", "Flagged"],
            [
                [c["label"], c["findings"], c["obligations"], c["flagged"]]
                for c in report["cases"]
            ],
        )
    )
    lines += ["", CAVEAT, ""]
    return "\n".join(lines)


# --- replay, check ----------------------------------------------------------


def _report_outputs(inputs: Inputs) -> tuple[bytes, bytes]:
    report = build_report(inputs)
    return _json_bytes(report), render_md(report).encode("utf-8")


def _cmd_replay(args: argparse.Namespace) -> int:
    inputs = _load_inputs(Path(args.inputs))
    json_bytes, md_bytes = _report_outputs(inputs)
    Path(args.out_json).write_bytes(json_bytes)
    Path(args.out_md).write_bytes(md_bytes)
    print(f"report written: gate ready={json.loads(json_bytes)['gate']['ready']}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    inputs = _load_inputs(Path(args.inputs))
    json_bytes, md_bytes = _report_outputs(inputs)
    report_path = Path(args.report)
    if not report_path.is_file():
        _message = "--report does not exist"
        raise _input_error(_message)
    if report_path.read_bytes() != json_bytes:
        _message = "report drift: the committed JSON differs from a fresh replay"
        raise _findings_error(_message)
    md_path = report_path.with_suffix(".md")
    if md_path.is_file() and md_path.read_bytes() != md_bytes:
        _message = "report drift: the committed markdown differs from its render"
        raise _findings_error(_message)
    print("report current")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    fr = sub.add_parser("freeze", help="build the private corpus")
    fr.add_argument("--snapshot", required=True)
    fr.add_argument("--manifest-sha256", required=True)
    fr.add_argument("--plan-dir", required=True)
    fr.add_argument("--plan-manifest", required=True)
    fr.add_argument("--plan-manifest-sha256", required=True)
    fr.add_argument("--out", required=True)
    fr.set_defaults(func=_cmd_freeze)
    rp = sub.add_parser("replay", help="score the recorded set and write the report")
    rp.add_argument("--inputs", required=True)
    rp.add_argument("--out-json", required=True)
    rp.add_argument("--out-md", required=True)
    rp.set_defaults(func=_cmd_replay)
    ck = sub.add_parser(
        "check", help="fail on drift between inputs and a committed report"
    )
    ck.add_argument("--inputs", required=True)
    ck.add_argument("--report", required=True)
    ck.set_defaults(func=_cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ReplayInputError as exc:
        print(f"replay_plan_rule_bar: input error: {exc}", file=sys.stderr)
        return 2
    except ReplayFindingsError as exc:
        print(f"replay_plan_rule_bar: findings: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
