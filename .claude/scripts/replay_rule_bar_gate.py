"""Schema 2 rules for the RFC 0024 P9 replay (#4257, P10).

Repo-scoped: ``scripts/replay_plan_rule_bar.py`` imports this module through a
``sys.path`` bootstrap. It imports the standard library and ``yaml`` only, never
``cw``, so a worker that loads ``.claude/scripts`` can import it.

Two private-input shapes are added to the replay's directory.

A deferral, an ``outcomes.yaml`` entry whose obligation moved to a named
ticket. It is handled while the ticket is open or completed, and never counts
as ``verified``::

    handling: deferred
    evidence:
      ticket: {number: 4400, state: open}

A human attestation, the optional ``attestation.yaml``. It binds a sampled
check to the exact inputs and records how many entries were checked, so a
partly human-labelled set can close the canonical requirement::

    schema_version: 2
    inputs_manifest_sha256: <64 hex>
    assignments_sha256: <64 hex of assignments.yaml bytes>
    outcomes_sha256: <64 hex of outcomes.yaml bytes>
    minimum_sample_size: 20
    sample_size: 20
    sampled_ids: [f0001, f0007]   # sample_size distinct corpus keys
    attester: "<who>"

The report carries the two counts only, never the ids or the attester.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import yaml

if TYPE_CHECKING:
    from pathlib import Path

TICKET_STATES: Final = ("open", "completed", "not_planned", "duplicate", "missing")
HANDLED_TICKET_STATES: Final = ("open", "completed")
HANDLING_DEFERRED: Final = "deferred"
DEFERRAL_KEYS: Final = frozenset({"ticket"})
TICKET_KEYS: Final = frozenset({"number", "state"})
ATTESTATION_FILE: Final = "attestation.yaml"
ATTESTATION_KEYS: Final = frozenset(
    {
        "schema_version",
        "inputs_manifest_sha256",
        "assignments_sha256",
        "outcomes_sha256",
        "minimum_sample_size",
        "sample_size",
        "sampled_ids",
        "attester",
    }
)
_ERROR_PREFIX: Final = f"{ATTESTATION_FILE}: "


def ticket_problem(ticket: dict[str, Any]) -> str | None:
    """Why *ticket* is not a ``{number, state}`` pair, or ``None`` when it is."""
    number = ticket["number"]
    if type(number) is int and number >= 1 and ticket["state"] in TICKET_STATES:
        return None
    return "evidence ticket needs a positive issue number and a state in " + ", ".join(
        TICKET_STATES
    )


def deferral_handled(evidence: dict[str, Any]) -> bool:
    """True when the ticket a deferral names is still open or already completed."""
    return bool(evidence["ticket"]["state"] in HANDLED_TICKET_STATES)


def _value_problem(doc: dict[str, Any], keys: set[str]) -> str | None:
    """Why the attestation's own values do not hold together, or ``None``."""
    minimum = doc["minimum_sample_size"]
    if type(minimum) is not int or minimum < 1:
        return "minimum_sample_size must be a positive integer"
    ids = doc["sampled_ids"]
    if not (
        isinstance(ids, list)
        and all(isinstance(item, str) for item in ids)
        and len(set(ids)) == len(ids)
        and set(ids) <= keys
    ):
        return "sampled_ids must be distinct corpus keys"
    if type(doc["sample_size"]) is not int or doc["sample_size"] != len(ids):
        return "sample_size must equal the number of sampled_ids"
    attester = doc["attester"]
    if not isinstance(attester, str) or not attester.strip():
        return "attester must be a non-empty string"
    return None


def _attestation_problem(
    doc: object, expected: dict[str, object], keys: set[str]
) -> str | None:
    """Why *doc* is not a valid attestation for these inputs, or ``None``."""
    if not isinstance(doc, dict):
        return "expected a mapping"
    if set(doc) != ATTESTATION_KEYS:
        extra = sorted(set(doc) - ATTESTATION_KEYS)
        missing = sorted(ATTESTATION_KEYS - set(doc))
        return f"unexpected keys {extra}, missing keys {missing}"
    for name, value in expected.items():
        if doc[name] != value:
            return f"{name} does not match the inputs"
    return _value_problem(doc, keys)


def load_attestation(
    root: Path, expected: dict[str, object], keys: set[str]
) -> dict[str, Any] | None:
    """The validated ``attestation.yaml`` under *root*, or ``None`` when absent.

    *expected* holds the header values the file must repeat (its schema
    version and the three input digests); *keys* are the corpus keys a sample
    may name. Raises ``ValueError``, each message prefixed with the file name.
    """
    path = root / ATTESTATION_FILE
    if not path.is_file():
        return None
    try:
        doc = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError as exc:
        _message = _ERROR_PREFIX + "not valid YAML"
        raise ValueError(_message) from exc
    problem = _attestation_problem(doc, expected, keys)
    if problem is not None:
        _message = _ERROR_PREFIX + problem
        raise ValueError(_message)
    return dict(doc)


def canonical_block(
    assignment_assigners: list[str],
    outcome_assigners: list[str],
    attestation: dict[str, Any] | None,
) -> dict[str, Any]:
    """The report's ``canonical`` block: human labels and the attested sample.

    ``complete`` when every entry is human; ``sampled`` when an attestation
    reaches its own recorded minimum; ``missing`` with no human label and no
    such attestation; otherwise ``incomplete``.
    """
    assignments_human = assignment_assigners.count("human")
    outcomes_human = outcome_assigners.count("human")
    human = assignments_human + outcomes_human
    required = len(assignment_assigners) + len(outcome_assigners)
    minimum = attestation["minimum_sample_size"] if attestation else 0
    size = attestation["sample_size"] if attestation else 0
    attested = attestation is not None and size >= minimum
    if human == 0 and not attested:
        status = "missing"
    elif human == required:
        status = "complete"
    elif attested:
        status = "sampled"
    else:
        status = "incomplete"
    return {
        "status": status,
        "assignments_required": len(assignment_assigners),
        "assignments_human": assignments_human,
        "outcomes_required": len(outcome_assigners),
        "outcomes_human": outcomes_human,
        "attested_sample_minimum": minimum,
        "attested_sample_size": size,
    }


def gate_md_lines(report: dict[str, Any]) -> list[str]:
    """The markdown gate line for the attested sample; none on a schema 1 report."""
    canonical = report["canonical"]
    if "attested_sample_size" not in canonical:
        return []
    return [
        f"- Attested sample: {canonical['attested_sample_size']} entries, recorded "
        f"minimum {canonical['attested_sample_minimum']} (basis: `{report['basis']}`)"
    ]


def obligation_md_lines(report: dict[str, Any]) -> list[str]:
    """The markdown deferral and shipped-flag lines; none on a schema 1 report."""
    obligations = report["obligations"]
    if "flagged_shipped" not in obligations:
        return []
    basis = report["basis"]
    deferred = {
        o: obligations[o]["handling"][HANDLING_DEFERRED]
        for o in ("downgrade", "original")
    }
    return [
        f"- Deferred to a named ticket: downgrade {deferred['downgrade']}, original "
        f"{deferred['original']} (basis: `{basis}`).",
        f"- Flagged on shipped tickets, both origins: {obligations['flagged_shipped']} "
        f"(basis: `{basis}`). Only a finding on a ticket shipped at freeze is flagged; "
        "`shipped_at_freeze` is ticket-level.",
    ]
