"""``approve --scope-drift`` when IMPL parked before the first push (#4442).

``origin`` has no branch yet, so the grant may bind to the row's recorded stage
base, but only while the local branch is still exactly there. The client
workspace is a real git repository; the two ``gh`` lookups are stubbed.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result import PLAN_SCOPE_DRIFT_BLOCKER_REASON
from cw.dev_queue import approve_scope_drift_ticket
from cw.exceptions import ApproveGateError
from cw.models import QueueItemStatus, Stage
from cw.stage_verification.impl_gates import approved_extra
from tests._shared.git_repos import git_in
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    cmd,
    install_acme_client,
    make_blocked,
    queue_row,
    seed_queue,
    write_lane_client,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.dev_queue.scope_drift import ScopeDriftApproval

_BRANCH = f"dev/{ACME_TICKET}"
_ORIGIN_SHA = "c" * 40
_FILES = ["a.py", "b.py"]
_NO_SHA: tuple[str | None, bool] = (None, True)
_ABSENT: tuple[bool | None, bool] = (False, True)
_RETRY = cmd("approve", f"--scope-drift {','.join(_FILES)}")
_UNRESOLVED = f"could not resolve the head of origin/{_BRANCH}"


@dataclass
class _Lookups:
    """The branches each stubbed ``gh`` lookup was asked about."""

    head: list[str] = field(default_factory=list)
    exists: list[str] = field(default_factory=list)


@pytest.fixture
def repo(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """The ``acme`` workspace, checked out on the ticket branch."""
    path = make_git_repo("ws")
    git_in(path, "checkout", "-b", _BRANCH)
    install_acme_client(tmp_path, monkeypatch)
    monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: "test-operator")
    return path


def _stub_lookups(
    monkeypatch: pytest.MonkeyPatch,
    *,
    head: tuple[str | None, bool] = _NO_SHA,
    exists: tuple[bool | None, bool] = _ABSENT,
) -> _Lookups:
    lookups = _Lookups()

    def _head(
        branch: str, *, timeout: int = 10, cwd: Path | None = None
    ) -> tuple[str | None, bool]:
        del timeout, cwd
        lookups.head.append(branch)
        return head

    def _exists(
        branch: str, *, timeout: int = 10, cwd: Path | None = None
    ) -> tuple[bool | None, bool]:
        del timeout, cwd
        lookups.exists.append(branch)
        return exists

    monkeypatch.setattr("cw.dev_queue.scope_drift.branch_head_sha_on_origin", _head)
    monkeypatch.setattr("cw.dev_queue.scope_drift.branch_exists_on_origin", _exists)
    return lookups


def _park(base: str | None, *, branch: str | None = None) -> None:
    seed_queue(
        [
            make_blocked(
                stage=Stage.IMPL,
                blocked_reason=PLAN_SCOPE_DRIFT_BLOCKER_REASON,
                stage_base_ref=base,
                branch=branch,
            )
        ]
    )


def _base(repo: Path) -> str:
    return git_in(repo, "rev-parse", "HEAD")


def _commit(repo: Path) -> None:
    git_in(repo, "commit", "--allow-empty", "-m", "work")


def _approve() -> ScopeDriftApproval:
    return approve_scope_drift_ticket(ACME_TICKET, ACME, _FILES)


def _refusal() -> str:
    """The refusal message, asserting that the row was left as it was."""
    before = queue_row()
    with pytest.raises(ApproveGateError) as caught:
        _approve()
    assert queue_row() == before
    message = str(caught.value)
    assert _RETRY in message
    return message


def _push_command(repo: Path) -> str:
    return f"git -C {shlex.quote(str(repo))} push origin {_BRANCH}"


def test_unpushed_branch_at_the_base_binds_the_base(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _base(repo)
    _park(base)
    lookups = _stub_lookups(monkeypatch)

    result = _approve()

    assert result["approved_head"] == base
    row = queue_row()
    assert row.status == QueueItemStatus.PENDING
    assert row.scope_drift_approved_head == base
    assert row.scope_grants[-1].head == base
    assert lookups.exists == [_BRANCH]


def test_base_bound_grant_still_applies_after_a_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _park(_base(repo))
    _stub_lookups(monkeypatch)
    _approve()
    _commit(repo)

    assert approved_extra(repo, queue_row()) == (_FILES, [])


def test_recorded_row_branch_is_the_one_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _base(repo)
    git_in(repo, "branch", "feature/recorded")
    _commit(repo)
    _park(base, branch="feature/recorded")
    lookups = _stub_lookups(monkeypatch)

    assert _approve()["approved_head"] == base
    assert lookups.exists == ["feature/recorded"]


def test_local_commit_past_the_base_is_refused_with_a_push_hint(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _park(_base(repo))
    _commit(repo)
    _stub_lookups(monkeypatch)

    message = _refusal()

    assert f"origin has no {_BRANCH}" in message
    assert "is not at this stage's recorded base" in message
    assert "If it holds the work" in message
    assert _push_command(repo) in message


def test_no_recorded_base_is_refused_with_a_check_then_push_hint(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _park(None)
    _stub_lookups(monkeypatch)

    message = _refusal()

    assert f"origin has no {_BRANCH}" in message
    assert "no stage base was recorded" in message
    assert f"Check what {_BRANCH} holds, then run" in message
    assert _push_command(repo) in message
    assert "recorded base" not in message


@pytest.mark.parametrize("stamp", ["head", None, ""], ids=["recorded", "none", "blank"])
def test_missing_local_branch_is_refused_without_a_push_hint(
    repo: Path, monkeypatch: pytest.MonkeyPatch, stamp: str | None
) -> None:
    base = _base(repo) if stamp == "head" else stamp
    git_in(repo, "checkout", "main")
    git_in(repo, "branch", "-D", _BRANCH)
    _park(base)
    _stub_lookups(monkeypatch)

    message = _refusal()

    assert f"origin has no {_BRANCH}" in message
    assert f"no local branch {_BRANCH} could be read" in message
    assert "push origin" not in message
    assert "recorded base" not in message


@pytest.mark.parametrize(
    ("head", "exists", "exists_asked"),
    [
        (_NO_SHA, (None, True), True),
        (_NO_SHA, (True, True), True),
        ((None, False), _ABSENT, False),
    ],
    ids=["existence-unknown", "branch-exists", "no-gh"],
)
def test_anything_but_a_definite_absence_keeps_the_old_refusal(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    head: tuple[str | None, bool],
    exists: tuple[bool | None, bool],
    exists_asked: bool,
) -> None:
    _park(_base(repo))
    lookups = _stub_lookups(monkeypatch, head=head, exists=exists)

    message = _refusal()

    assert _UNRESOLVED in message
    assert "push origin" not in message
    assert lookups.exists == ([_BRANCH] if exists_asked else [])


def test_resolved_origin_head_wins_without_an_existence_lookup(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _park(_base(repo))
    lookups = _stub_lookups(monkeypatch, head=(_ORIGIN_SHA, True))

    assert _approve()["approved_head"] == _ORIGIN_SHA
    assert lookups.exists == []


def test_push_hint_quotes_the_repository_path(
    repo: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spaced = make_git_repo("w s")
    git_in(spaced, "checkout", "-b", _BRANCH)
    write_lane_client(ACME, spaced)
    _park(None)
    _stub_lookups(monkeypatch)

    assert f"git -C '{spaced}' push origin {_BRANCH}" in _refusal()
