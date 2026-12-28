"""Roster-entry builders over captured ``claude agents --json`` fixtures.

The harness roster is a system we do not own, so every entry a test feeds a
roster-driven sweep starts from a fixture under ``tests/fixtures/`` and is only
overridden or trimmed here, never invented:

- ``FINISHED_JOB_FIXTURE``: a finished background job (``state: "done"``,
  ``status: "busy"``, #4034). Built strictly from the key list of the
  operator's real capture (R1 on #4034), because no live ``done`` entry was
  available on the implementing machine; ``kind``, ``name`` and
  ``startedAt`` value shapes come from the waiting fixture.
- ``WAITING_PERMISSION_FIXTURE``: a worker blocked on a permission prompt
  (#3957), reported shape.

Plain helpers, no fixtures, stdlib imports only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypedDict, Unpack

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
FINISHED_JOB_FIXTURE = _FIXTURES / "claude_agents_finished_job.json"
WAITING_PERMISSION_FIXTURE = _FIXTURES / "claude_agents_waiting_permission.json"


class _WaitingOverrides(TypedDict, total=False):
    """The captured permission-wait entry's keys, each overridable (typing only)."""

    id: object
    cwd: object
    kind: object
    name: object
    pid: object
    sessionId: object
    startedAt: object
    status: object
    state: object
    tempo: object
    waitingFor: object


def agent_entry(
    *,
    fixture: Path = FINISHED_JOB_FIXTURE,
    drop: tuple[str, ...] = (),
    **overrides: object,
) -> dict[str, object]:
    """Element 0 of *fixture*, with *overrides* applied and *drop* keys removed.

    ``drop`` runs after ``overrides``, so a missing key (the roster drops keys
    at random) is expressible.
    """
    entries = json.loads(fixture.read_text(encoding="utf-8"))
    entry: dict[str, object] = dict(entries[0])
    entry.update(overrides)
    for key in drop:
        entry.pop(key, None)
    return entry


def waiting_agent(**overrides: Unpack[_WaitingOverrides]) -> dict[str, object]:
    """The permission-wait entry with *overrides* applied."""
    return agent_entry(fixture=WAITING_PERMISSION_FIXTURE, **overrides)
