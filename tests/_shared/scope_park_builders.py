"""Shared builders for the plan scope drift recovery tests (#4042).

Plain functions and constants, no fixtures, so this module is not registered in
``tests/conftest.py`` (precedent: ``scope_grant_builders``). Every builder
agrees on one identity (client ``acme``, ticket ``T-1``, one row
``created_at``), so a receipt and the row built by :func:`make_recovered_task`
belong together by default and a test overrides exactly the field it exercises.
All values are synthetic.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypedDict

from cw._util import claude_project_dir
from cw.codex_review import make_codex_blocked
from cw.config import get_client, load_state, save_state
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.dev_queue.scope_recovery import (
    RecoveryRequest,
    record_scope_blocker,
    recover_plan_scope_drift,
)
from cw.dev_queue.scope_recovery_snapshot import recovery_snapshot
from cw.models import QueueItemStatus, SessionStatus, Stage
from cw.models.pr_ref import PrRef
from cw.models.scope_recovery import (
    PlanSignature,
    PlanSignatureHold,
    ScopeBlockerBinding,
    ScopeRecoveryReceipt,
    ScopeRetryProof,
    blocker_digest,
)
from cw.models.tasks.ticket_task import TicketTask
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.review_convergence import (
    bind_confirm_verdict,
    load_ledger,
    save_ledger,
    save_round_verdict,
)
from cw.scope_grants import review_policy_fingerprint
from cw.scope_recovery_facts import read_recovery_facts
from cw.stage_verification.impl_gates import (
    SCOPE_SCRIPT_NAME,
    measure_installed_scope,
    scope_policy_fingerprint,
)
from cw.worktree import worktree_path_for
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._review_convergence_helpers import engine_confirm_verdict
from tests._shared.default_paths import default_path
from tests._shared.git_repos import add_bare_origin, git_in
from tests._shared.scope_grant_builders import drift_details
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    make_task,
    queue_row,
    seed_queue,
)
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import pytest

    from cw.dev_queue.merge_prerequisites import PrerequisiteResult
    from cw.dev_queue.scope_recovery import RecoveryResult
    from cw.dev_queue.scope_recovery_snapshot import RecoverySnapshot
    from cw.dev_queue.scope_recovery_state import RecoveryFacts
    from cw.models.scope_recovery import ScopeRecoveryAction
    from cw.native_daemon import NativeDaemonClient

# The ``TicketTask`` fields left out of a dump while unset or empty: the sole
# exception to the full-field ``tasks --json`` contract (#1618). A literal on
# purpose, so a new conditionally dumped field fails the full-field guards.
RECOVERY_ONLY_FIELDS: Final[frozenset[str]] = frozenset(
    {"plan_signature", "plan_hold", "scope_recoveries", "park_blocker_digest"}
)

PARK_CLIENT: Final = "acme"
PARK_TICKET: Final = "T-1"
PARK_ROW_CREATED: Final = datetime(2026, 11, 2, tzinfo=UTC)
PARK_PARKED_AT: Final = datetime(2026, 11, 3, tzinfo=UTC)
PARK_APPLIED_AT: Final = datetime(2026, 11, 4, tzinfo=UTC)
PARK_HEAD: Final = "a" * 40
PARK_BASE: Final = "b" * 40
PARK_DIGEST: Final = "d" * 64
PARK_FINGERPRINT: Final = "f" * 64
PARK_PR_URL: Final = "https://github.com/acme/widgets/pull/7"
PARK_WORKTREE: Final = "/work/acme/t-1"
PARK_CLAUDE_SESSION: Final = "0f0e0d0c-1111-2222-3333-444455556666"
# Records captured from a Claude Code plan-stage session, values redacted.
_STATION_RECORDS: Final = (
    Path(__file__).parent.parent / "fixtures" / "claude_plan_station_records.json"
)


class RecoveryParkOptions(TypedDict, total=False):
    """The keyword options of :func:`build_recovery_park`."""

    own_extras: Sequence[str]
    second_upstream: Sequence[str]
    reported_extras: Sequence[str] | None
    signed: bool
    legacy: bool
    client_extra: Mapping[str, object] | None


class RecoverOptions(TypedDict, total=False):
    """The keyword options of :func:`recover_park`."""

    request: RecoveryRequest | None
    read_facts: Callable[[TicketTask], RecoveryFacts]
    repo: str | None
    bounded: bool


def make_plan_signature(**overrides: object) -> PlanSignature:
    """A valid operator signature with keyword overrides."""
    kwargs: dict[str, object] = {
        "plan_fingerprint": PARK_FINGERPRINT,
        "files": ["src/widgets.py"],
        "worktree": PARK_WORKTREE,
        "review_policy": "review-policy",
        "scope_policy": "scope-policy",
        "mechanism": "operator",
        "actor": "octo",
        "human_required": True,
        "signed_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return PlanSignature.model_validate(kwargs)


def make_plan_hold(**overrides: object) -> PlanSignatureHold:
    """A freshly applied, unreviewed and unsigned hold with keyword overrides."""
    kwargs: dict[str, object] = {
        "transition_id": "1" * 32,
        "applied_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return PlanSignatureHold.model_validate(kwargs)


def make_blocker_binding(**overrides: object) -> ScopeBlockerBinding:
    """A valid external blocker binding with keyword overrides."""
    kwargs: dict[str, object] = {
        "session_id": "sess-1",
        "parked_at": PARK_PARKED_AT,
        "blocker_digest": PARK_DIGEST,
        "head_sha": PARK_HEAD,
        "base_branch": "main",
        "bound_base_oid": PARK_BASE,
        "plan_fingerprint": PARK_FINGERPRINT,
        "fence": ["src/widgets.py"],
        "park_extra_files": ["src/upstream.py"],
        "actor": "octo",
        "bound_at": PARK_APPLIED_AT,
    }
    kwargs.update(overrides)
    return ScopeBlockerBinding.model_validate(kwargs)


def make_retry_proof(**overrides: object) -> ScopeRetryProof:
    """A valid retry proof with keyword overrides."""
    kwargs: dict[str, object] = {
        "blocker_repo": "acme/widgets",
        "blocker_pr": 8,
        "base_branch": "main",
        "bound_base_oid": PARK_BASE,
        "proof_base_oid": "c" * 40,
        "bound_fork_oid": "1" * 40,
        "proof_fork_oid": "2" * 40,
        "blocker_head_oid": "3" * 40,
        "merge_commit": "4" * 40,
        "plan_fingerprint": PARK_FINGERPRINT,
        "review_policy": "review-policy",
        "scope_policy": "scope-policy",
        "proof_extra_files": [],
    }
    kwargs.update(overrides)
    return ScopeRetryProof.model_validate(kwargs)


def make_receipt(**overrides: object) -> ScopeRecoveryReceipt:
    """An open retry receipt with keyword overrides.

    Pass ``action="replan"`` (and ``proof=None``) for a replan receipt.
    """
    kwargs: dict[str, object] = {
        "transition_id": "2" * 32,
        "action": "retry-original-plan",
        "client": PARK_CLIENT,
        "ticket_id": PARK_TICKET,
        "row_created_at": PARK_ROW_CREATED,
        "state": "pending",
        "park_token": f"recovery-{'5' * 64}",
        "parked_at": PARK_PARKED_AT,
        "session_id": "sess-1",
        "blocker_digest": PARK_DIGEST,
        "head_sha": PARK_HEAD,
        "pr_url": PARK_PR_URL,
        "worktree": PARK_WORKTREE,
        "actor": "octo",
        "applied_at": PARK_APPLIED_AT,
        "from_stage": "impl",
        "to_stage": "impl",
        "park_extra_files": ["src/upstream.py"],
        "proof": make_retry_proof(),
    }
    kwargs.update(overrides)
    return ScopeRecoveryReceipt.model_validate(kwargs)


def make_recovered_task(**overrides: object) -> TicketTask:
    """A row with all of :data:`RECOVERY_ONLY_FIELDS` populated."""
    kwargs: dict[str, object] = {
        "ticket_id": PARK_TICKET,
        "client": PARK_CLIENT,
        "created_at": PARK_ROW_CREATED,
        "plan_signature": make_plan_signature(),
        "plan_hold": make_plan_hold(),
        "scope_recoveries": [make_receipt()],
        "park_blocker_digest": PARK_DIGEST,
    }
    kwargs.update(overrides)
    return TicketTask.model_validate(kwargs)


RECOVERY_SLUG: Final = "example/widgets"
RECOVERY_PR_URL: Final = "https://github.com/example/widgets/pull/7"
RECOVERY_BLOCKER_NUMBER: Final = 8
RECOVERY_BLOCKER_URL: Final = "https://github.com/example/widgets/pull/8"
RECOVERY_BRANCH: Final = "topic/widget"
RECOVERY_SESSION: Final = "sess-impl"
RECOVERY_FENCE: Final = "src/widgets.py"
RECOVERY_UPSTREAM: Final[tuple[str, ...]] = tuple(
    f"src/upstream_{index}.py" for index in range(6)
)
RECOVERY_PLAN: Final = f"# Plan\n\n## Files Modified\n\n- {RECOVERY_FENCE}\n"
_BASE_REF_API: Final = "repos/{owner}/{repo}/git/refs/heads/main"
_REPO_SCRIPTS = Path(__file__).resolve().parents[2] / ".claude" / "scripts"
# ``gh pr view`` of a merged PR, captured with values redacted.
_MERGED_PR_VIEW = (
    Path(__file__).parent.parent / "fixtures" / "gh_pr_view_merged_prerequisite.json"
)


def install_scope_gate() -> Path:
    """Publish the real scope gate script into the test HOME."""
    installed = Path.home() / ".claude" / "scripts" / SCOPE_SCRIPT_NAME
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_bytes((_REPO_SCRIPTS / SCOPE_SCRIPT_NAME).read_bytes())
    return installed


def merged_pr_view(
    *,
    merge_commit: str,
    head: str,
    files: Sequence[str],
    overrides: Mapping[str, object] | None = None,
) -> str:
    """The captured merged-PR reply with this repository's values."""
    view = json.loads(_MERGED_PR_VIEW.read_text(encoding="utf-8"))
    template = view["files"][0]
    view["files"] = [{**template, "path": path} for path in files]
    view["changedFiles"] = len(files)
    view["mergeCommit"]["oid"] = merge_commit
    view["headRefOid"] = head
    view.update(overrides or {})
    return json.dumps(view)


def _commit_files(repo: Path, branch: str, base: str, files: Sequence[str]) -> str:
    git_in(repo, "checkout", "-q", "-b", branch, base)
    for relpath in files:
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {branch}\n", encoding="utf-8")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-q", "-m", branch)
    git_in(repo, "push", "-q", "origin", branch)
    head = git_in(repo, "rev-parse", "HEAD")
    git_in(repo, "checkout", "-q", "main")
    return head


@dataclass
class RecoveryPark:
    """A real adopted scope drift park: repository, worktree, queue and gh.

    ``base`` is origin's ``main`` at the park; the adopted head is built on the
    dependency branch ``dep``, so its extras are that branch's files.
    """

    repo: Path
    origin: Path
    worktree: Path
    head: str
    base: str
    dep: str
    dep_head: str
    extras: list[str]
    gh: FakeGhCli

    def row(self) -> TicketTask:
        return queue_row()

    def edit_row(self, **fields: object) -> None:
        """Overwrite fields of the persisted row."""
        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == ACME_TICKET)
        for name, value in fields.items():
            setattr(task, name, value)
        save_dev_queue(store)

    def edit_session(self, **fields: object) -> None:
        state = load_state()
        session = next(s for s in state.sessions if s.id == RECOVERY_SESSION)
        for name, value in fields.items():
            setattr(session, name, value)
        save_state(state)

    def snapshot(self) -> RecoverySnapshot:
        task = self.row()
        return recovery_snapshot(
            task, read_recovery_facts(task), load_dev_queue().tasks
        )

    def token(self) -> str:
        return self.snapshot().token

    def request(self, action: ScopeRecoveryAction, **overrides: str) -> RecoveryRequest:
        fields = {"expected_head": self.head, "expected_park": self.token()}
        fields.update(overrides)
        return RecoveryRequest(action=action, **fields)

    def script_adopted_pr(self, **overrides: object) -> None:
        """Answer the live head check of the adopted PR."""
        view: dict[str, object] = {
            "headRefName": RECOVERY_BRANCH,
            "headRefOid": self.head,
            "baseRefName": "main",
            "state": "OPEN",
            "isCrossRepository": False,
        }
        view.update(overrides)
        self.gh.reply("pr", "view", RECOVERY_PR_URL, stdout=json.dumps(view))

    def script_base(self, oid: str) -> None:
        """Answer the origin base head read."""
        self.gh.reply("api", _BASE_REF_API, stdout=f"{oid}\n")

    def script_blocker(self, stdout: str) -> None:
        self.gh.reply("pr", "view", RECOVERY_BLOCKER_URL, stdout=stdout)

    def bind(self, number: int = RECOVERY_BLOCKER_NUMBER) -> PrerequisiteResult:
        """Record PR *number* as the park's blocker while ``main`` is at the park."""
        return record_scope_blocker(
            ACME_TICKET,
            ACME,
            PrRef(number=number),
            park=self.token(),
            read_facts=read_recovery_facts,
            repo=RECOVERY_SLUG,
            bound_base_oid=self.base,
            actor="octo",
        )

    def land(self, *, squash: bool = False, branch: str | None = None) -> str:
        """Merge the dependency into origin ``main``; return the new tip."""
        source = branch or self.dep
        if squash:
            git_in(self.repo, "merge", "-q", "--squash", source)
            git_in(self.repo, "commit", "-q", "-m", f"squash {source}")
        else:
            git_in(self.repo, "merge", "-q", "--no-ff", "-m", "merge", source)
        git_in(self.repo, "push", "-q", "origin", "main")
        tip = git_in(self.repo, "rev-parse", "HEAD")
        self.script_base(tip)
        return tip

    def merge_blocker(
        self, *, squash: bool = False, files: Sequence[str] = RECOVERY_UPSTREAM
    ) -> str:
        """Land the dependency and report its PR as merged."""
        tip = self.land(squash=squash)
        self.script_blocker(
            merged_pr_view(merge_commit=tip, head=self.dep_head, files=files)
        )
        return tip


def build_recovery_park(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    own_extras: Sequence[str] = (),
    second_upstream: Sequence[str] = (),
    reported_extras: Sequence[str] | None = None,
    signed: bool = True,
    legacy: bool = False,
    client_extra: Mapping[str, object] | None = None,
) -> RecoveryPark:
    """An adopted ``acme`` row parked ``plan_scope_drift`` on a real repository.

    The signed plan names one file. The adopted head sits on the dependency
    branch (six upstream files), plus *second_upstream* on a further branch and
    *own_extras* of its own. *reported_extras* replaces the paths the park
    recorded. A *legacy* park has no digest and no signature.
    """
    monkeypatch.chdir(tmp_path)
    repo = make_git_repo("recovery-ws")
    (repo / "src").mkdir()
    (repo / RECOVERY_FENCE).write_text("widgets = 1\n", encoding="utf-8")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-q", "-m", "widgets")
    origin = add_bare_origin(repo)
    base = git_in(repo, "rev-parse", "HEAD")
    dep = "dep/upstream"
    dep_head = _commit_files(repo, dep, "main", RECOVERY_UPSTREAM)
    parent = dep
    if second_upstream:
        parent = "dep/second"
        _commit_files(repo, parent, dep, second_upstream)
    head = _commit_files(repo, RECOVERY_BRANCH, parent, [RECOVERY_FENCE, *own_extras])
    write_clients_yaml(
        ClientSpec(
            ACME,
            repo,
            worktree_base=tmp_path / "dispatched",
            extra=client_extra or {},
        )
    )
    worktree = worktree_path_for(get_client(ACME), RECOVERY_BRANCH)
    git_in(repo, "worktree", "add", "-q", str(worktree), RECOVERY_BRANCH)
    install_scope_gate()
    plan_path = worktree / ".cw" / "plan.md"
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text(RECOVERY_PLAN, encoding="utf-8")
    extras = sorted(
        [*RECOVERY_UPSTREAM, *second_upstream, *own_extras]
        if reported_extras is None
        else reported_extras
    )
    _seed_park(worktree, head, extras, signed=signed and not legacy, legacy=legacy)
    park = RecoveryPark(
        repo=repo,
        origin=origin,
        worktree=worktree,
        head=head,
        base=base,
        dep=dep,
        dep_head=dep_head,
        extras=extras,
        gh=FakeGhCli().install(monkeypatch),
    )
    park.script_adopted_pr()
    park.script_base(base)
    return park


def _seed_park(
    worktree: Path, head: str, extras: list[str], *, signed: bool, legacy: bool
) -> None:
    """Persist the parked row and the terminal session that recorded the park."""
    details = drift_details(extras)
    fields: dict[str, object] = {
        "status": QueueItemStatus.BLOCKED_ON_USER,
        "stage": Stage.IMPL,
        "blocked_reason": "plan_scope_drift",
        "branch": RECOVERY_BRANCH,
        "adopted_head_sha": head,
        "adopted_pr_url": RECOVERY_PR_URL,
        "pr_url": RECOVERY_PR_URL,
        "worktree_path": worktree,
        "session_id": RECOVERY_SESSION,
        "created_at": PARK_ROW_CREATED,
        "completed_at": PARK_PARKED_AT,
        "park_blocker_digest": None
        if legacy
        else blocker_digest("plan_scope_drift", details),
    }
    if signed:
        fingerprint = compute_plan_draft_fingerprint(RECOVERY_PLAN)
        fields["plan_approved_at"] = PARK_ROW_CREATED
        fields["plan_approved_fingerprint"] = fingerprint
        fields["plan_signature"] = make_plan_signature(
            plan_fingerprint=fingerprint,
            files=[RECOVERY_FENCE],
            worktree=str(worktree),
            review_policy=review_policy_fingerprint(get_client(ACME).review),
            scope_policy=scope_policy_fingerprint(worktree),
        )
    task = make_task(**fields)
    session = bound_session_for(
        task,
        worktree_path=worktree,
        stage=Stage.IMPL,
        status=SessionStatus.COMPLETED,
        started_at=PARK_ROW_CREATED + timedelta(hours=1),
    )
    session.last_result = make_codex_blocked(
        ticket_id=ACME_TICKET,
        worktree=worktree,
        reason="plan_scope_drift",
        details=details,
        stage_reached="stage2_impl",
    ).model_dump(mode="json")
    seed_queue([task], sessions=[session])


def recover_park(
    park: RecoveryPark,
    daemon: NativeDaemonClient,
    action: ScopeRecoveryAction = "replan",
    *,
    request: RecoveryRequest | None = None,
    read_facts: Callable[[TicketTask], RecoveryFacts] = read_recovery_facts,
    repo: str | None = RECOVERY_SLUG,
    bounded: bool = False,
) -> RecoveryResult:
    """Run one recovery of *park* through the library, as the CLI wires it."""
    return recover_plan_scope_drift(
        ACME_TICKET,
        ACME,
        request or park.request(action),
        read_facts=read_facts,
        repo=repo,
        actor="octo",
        native_daemon=daemon,
        meter=measure_installed_scope,
        bounded=bounded,
    )


def write_confirm_ledger(worktree: Path, head: str, *, ticket_id: str) -> Path:
    """The confirm evidence a guarded scope drift grant is read from."""
    ledger_path = worktree / ".cw" / "review-convergence.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    finding = {
        "severity": "MUST_FIX",
        "file": "src/widget.py",
        "summary_normalized": "Cover the widget",
    }
    confirm = {
        "round": 2,
        "kind": "confirm",
        "backend": "claude",
        "reviewed_sha": head,
        "new_accepted": 1,
        "new_fix": 1,
        "new_operator_action": 0,
        "new_settled": 0,
        "resurfaced_settled": 0,
        "clean": False,
        "roster": [],
        "recorded_at": "2026-01-01T00:00:00Z",
    }
    ledger_path.write_text(
        json.dumps(
            {
                "ticket_id": ticket_id,
                "fork_point": "f" * 40,
                "max_cycles": 2,
                "loop_backend": "codex",
                "confirm_backend": "claude",
                "checkpoint_3a_sha": head,
                "status": "stopped",
                "stop_reason": "confirm_must_fix",
                "stop_identities": [finding],
                "rounds": [confirm],
            }
        ),
        encoding="utf-8",
    )
    verdict = engine_confirm_verdict(
        must_fix=["Cover the widget"], sha=head, file="src/widget.py"
    )
    save_round_verdict(ledger_path, 2, verdict)
    ledger = load_ledger(ledger_path)
    assert ledger is not None
    save_ledger(ledger_path, bind_confirm_verdict(ledger, 2, verdict))
    return ledger_path


class PlanStationHarness:
    """Writes harness-shaped plan-station records for one parent session.

    *plan* is the text each station reads unless ``spawn`` is given another;
    spawn times are offsets in minutes from *since*.
    """

    def __init__(
        self,
        worktree: Path,
        *,
        plan: str,
        since: datetime = PARK_APPLIED_AT,
        csid: str = PARK_CLAUDE_SESSION,
    ) -> None:
        self._captured = json.loads(_STATION_RECORDS.read_text(encoding="utf-8"))
        self._plan = plan
        self._since = since
        self.project = claude_project_dir(worktree)
        self.subagents = self.project / csid / "subagents"
        self.subagents.mkdir(parents=True)
        self.parent = self.project / f"{csid}.jsonl"
        self.parent.write_text("", encoding="utf-8")

    def record(self, key: str) -> dict[str, object]:
        """A fresh copy of the captured record named *key*."""
        captured: dict[str, object] = copy.deepcopy(self._captured[key])
        return captured

    def _append(self, path: Path, record: object) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def spawn(
        self,
        station: str,
        agent_id: str,
        *,
        minutes: int = 5,
        finished: bool = True,
        reads: list[tuple[str, int, int]] | None = None,
        text: str | None = None,
        meta_type: str | None = None,
    ) -> None:
        """Record one station spawn, its meta file and its Read results."""
        use_id = f"toolu_{agent_id}"
        parent = copy.deepcopy(self._captured["parent_record"])
        stamp = self._since + timedelta(minutes=minutes)
        parent["timestamp"] = stamp.isoformat().replace("+00:00", "Z")
        block = parent["message"]["content"][0]
        block["id"] = use_id
        block["input"]["subagent_type"] = station
        self._append(self.parent, parent)
        meta = copy.deepcopy(self._captured["meta"])
        meta.update(
            {
                "agentType": meta_type or station,
                "toolUseId": use_id,
                "finished": finished,
            }
        )
        (self.subagents / f"agent-{agent_id}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        lines = (self._plan if text is None else text).split("\n")
        total = len(lines)
        transcript = self.subagents / f"agent-{agent_id}.jsonl"
        transcript.write_text("", encoding="utf-8")
        for path, start, count in reads or [
            (str(default_path("plan-for-review.md")), 1, total)
        ]:
            record = copy.deepcopy(self._captured["read_record"])
            record["toolUseResult"]["file"] = {
                "filePath": path,
                "content": "\n".join(lines[start - 1 : start - 1 + count]),
                "startLine": start,
                "numLines": count,
                "totalLines": total,
            }
            self._append(transcript, record)
