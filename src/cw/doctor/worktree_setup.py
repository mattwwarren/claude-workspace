"""Repeated reviewer worktree setup failures, for cw doctor (#4389).

A failed ``cw worktree setup`` does not fail a review: the isolation reviewer
runs no tests and says so in a note. Setup that always fails would therefore
quietly take test runs out of every review, so a client whose last two
completed setups both failed gets one advisory ``worktree-setup/<client>``
(``ok=True, warn=True``). Clients without ``worktree_setup`` emit nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cw.doctor._shared import CheckResult
from cw.worktree_setup import setup_outcomes

if TYPE_CHECKING:
    from cw.models import ClientConfig

_CHECK_NAME: Final = "worktree-setup"
_CONSECUTIVE_FAILURES: Final = 2

_FAILING = (
    "the last {count} `cw worktree setup` runs for client '{client}' failed, so its"
    " isolation reviewers run no tests. Latest: exit status {exit_status} in"
    " {worktree}: {detail}. Fix worktree_setup in clients.yaml, or remove it."
)


def _check_worktree_setup_failures(
    clients: dict[str, ClientConfig],
) -> list[CheckResult]:
    """Report each client whose latest reviewer worktree setups all failed."""
    results: list[CheckResult] = []
    for name, client in clients.items():
        if not client.worktree_setup:
            continue
        recent = setup_outcomes(name)[-_CONSECUTIVE_FAILURES:]
        failures = [record for record in recent if record.outcome == "failed"]
        if len(failures) < _CONSECUTIVE_FAILURES:
            continue
        latest = failures[-1]
        detail = _FAILING.format(
            count=_CONSECUTIVE_FAILURES,
            client=name,
            exit_status=latest.exit_status,
            worktree=latest.worktree,
            detail=latest.detail,
        )
        results.append(
            CheckResult(f"{_CHECK_NAME}/{name}", ok=True, warn=True, detail=detail)
        )
    return results
