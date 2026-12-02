"""Every doctor detector names the owning queue client on its finding (#2928).

``WedgeFinding.client`` defaults to ``None`` so the dataclass stays
constructible, which makes the default itself a silent hole: a new
``WedgeFinding(...)`` call that forgets ``client=`` would fail closed at reap
time (no row is reverted) without any test noticing. This module is the
enforcement: a static scan of every construction site under ``src/cw/doctor``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import cw.doctor

_DOCTOR_ROOT = Path(cw.doctor.__file__).resolve().parent
_FINDING_NAMES = frozenset({"WedgeFinding", "PendingWorktreeOccupiedFinding"})


def _construction_sites() -> list[tuple[str, int, bool]]:
    """``(relative path, line, passes client=)`` for every finding construction."""
    sites: list[tuple[str, int, bool]] = []
    for path in sorted(_DOCTOR_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else None
            if name not in _FINDING_NAMES:
                continue
            has_client = any(kw.arg == "client" for kw in node.keywords)
            rel = path.relative_to(_DOCTOR_ROOT).as_posix()
            sites.append((rel, node.lineno, has_client))
    return sites


def test_every_finding_construction_passes_client() -> None:
    sites = _construction_sites()
    # The scan must actually see the detectors, or a path change would pass vacuously.
    assert len(sites) >= 12, sites
    missing = [f"{rel}:{line}" for rel, line, ok in sites if not ok]
    assert missing == [], f"WedgeFinding construction without client=: {missing}"
