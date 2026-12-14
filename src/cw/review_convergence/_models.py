"""Data models and vocabulary of the converge-to-clean ledger (#2787).

Everything here is plain data. The state machine lives in the sibling modules
(``_engine``, ``_release``, ``_tip``); this module only names the shapes they
exchange. Entry models are frozen so an engine function that "returns a new
ledger" cannot accidentally mutate one it was handed.

Import these names from :mod:`cw.review_convergence`, not from this private
submodule.
"""

from __future__ import annotations

from typing import Final, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cw.exceptions import CwError
from cw.models.engine_round import EngineRoundBasis, EngineRoundRecord
from cw.review_adjudication import AdjudicationOutcome
from cw.review_convergence._identity import FindingIdentity
from cw.review_findings import ReviewVerdict

GatingSeverity = Literal["MUST_FIX", "SHOULD_FIX"]
#: Every round kind a ledger can hold. ``delta`` is recorded by
#: ``cw review converge delta-confirm``: a cw-recorded round over only the
#: conflict resolution of a default-branch merge (#2980), or over plain commits
#: proved to be the repo's own autofix output (#3729).
RoundKind = Literal["loop", "confirm", "delta"]
#: The kinds a worker may self-report through ``record-round``: never
#: ``delta``, which only ``cw review converge delta-confirm`` records.
RecordableRoundKind = Literal["loop", "confirm"]
#: Every :data:`RecordableRoundKind` value, derived so the runtime guard in
#: ``record_round`` cannot drift from the Literal.
RECORDABLE_ROUND_KINDS: Final[frozenset[str]] = frozenset(get_args(RecordableRoundKind))
ConfirmBackend = Literal["codex", "claude", "none"]
LedgerStatus = Literal["in_progress", "awaiting_confirm", "converged", "stopped"]
LEDGER_STATUS_IN_PROGRESS: LedgerStatus = "in_progress"
LEDGER_STATUS_AWAITING_CONFIRM: LedgerStatus = "awaiting_confirm"
LEDGER_STATUS_CONVERGED: LedgerStatus = "converged"
LEDGER_STATUS_STOPPED: LedgerStatus = "stopped"
Decision = Literal[
    "clean",
    "continue",
    "confirm_required",
    "stop_not_converging",
    "stop_max_cycles",
    "stop_operator_action",
    "stop_confirm_unavailable",
    "stop_confirm_escalated",
    "stop_confirm_must_fix",
]
DECISION_CLEAN: Final = "clean"
DECISION_CONTINUE: Final = "continue"
DECISION_CONFIRM_REQUIRED: Final = "confirm_required"
DECISION_STOP_NOT_CONVERGING: Final = "stop_not_converging"
DECISION_STOP_MAX_CYCLES: Final = "stop_max_cycles"
DECISION_STOP_OPERATOR_ACTION: Final = "stop_operator_action"
DECISION_STOP_CONFIRM_UNAVAILABLE: Final = "stop_confirm_unavailable"
DECISION_STOP_CONFIRM_ESCALATED: Final = "stop_confirm_escalated"
#: A confirm round recorded over a repo review engine pass raised a new
#: MUST_FIX (or a never-deferrable SHOULD_FIX): the engine's verdict is final,
#: so cw parks for the operator instead of dispatching a fix cycle (#3042).
DECISION_STOP_CONFIRM_MUST_FIX: Final = "stop_confirm_must_fix"
#: Every ``stop_*`` decision: the ledger left ``in_progress`` for ``stopped``.
STOP_DECISIONS: Final = frozenset(
    {
        DECISION_STOP_NOT_CONVERGING,
        DECISION_STOP_MAX_CYCLES,
        DECISION_STOP_OPERATOR_ACTION,
        DECISION_STOP_CONFIRM_UNAVAILABLE,
        DECISION_STOP_CONFIRM_ESCALATED,
        DECISION_STOP_CONFIRM_MUST_FIX,
    }
)
ReleaseCause = Literal[
    "new_commits", "max_cycles_raised", "operator_action_done", "identities_settled"
]
TipDecision = Literal["accepted", "rereview_required"]
TipReason = Literal[
    "no_clean_round",
    "head_not_origin_tip",
    "commits_after_clean_round",
    "tip_check_fetch_failed",
]
#: The tip check could not fetch ``origin/<branch>`` (refused, unreachable, git
#: missing), so the tip is unverified, not stale (#2910). Produced by the CLI
#: tip step and the changelog-repair fence, never by the pure ``evaluate_tip``.
TIP_CHECK_FETCH_FAILED: Final = "tip_check_fetch_failed"

#: ``ConvergenceLedger.stop_reason`` values. The field is a plain ``str`` (not a
#: Literal) so a ledger written by a newer cw with a reason this version does
#: not know still loads, and is treated as a terminal stop.
STOP_NO_PROGRESS = "no_progress"
STOP_OSCILLATION = "oscillation"
STOP_MAX_CYCLES = "max_cycles"
STOP_OPERATOR_ACTION = "operator_action"
#: The stop of a confirm round over an engine pass that raised park-class
#: findings (#3042). Released only by ``cw dev-queue approve
#: --override-must-fix`` or a ``requeue --stage impl --regress``.
STOP_CONFIRM_MUST_FIX = "confirm_must_fix"

#: ``ConfirmFailure.cause`` values for a confirm-backend outage (``cw review
#: confirm`` exit 3). The field stays a plain ``str``, like ``stop_reason``, so
#: a ledger carrying a cause this version does not know still loads.
CONFIRM_CAUSE_BINARY_MISSING: Final = "binary_missing"
CONFIRM_CAUSE_BACKEND_ERROR: Final = "backend_error"
CONFIRM_CAUSE_CRASH: Final = "crash"
CONFIRM_FAILURE_CAUSES: Final = (
    CONFIRM_CAUSE_BINARY_MISSING,
    CONFIRM_CAUSE_BACKEND_ERROR,
    CONFIRM_CAUSE_CRASH,
)

#: ``detect_no_progress`` compares this many consecutive round-to-round counts.
STALL_WINDOW = 2

#: A window whose smallest ``new_accepted`` count is at or below this is
#: never a stall: one new finding a round is a loop still fixing small items
#: (14,6,5,1,1,3), not a stalled one. ``max_cycles`` and oscillation bound it.
STALL_NOISE_FLOOR = 1

#: The JSON key ``converge init`` / ``status`` / ``verify-tip`` / ``finalize``
#: emit (as ``true``) when HEAD is past the last clean round by tolerated
#: default-branch merges only (#2861). Every emitter spells it from this one
#: constant.
DEFAULT_MERGE_TOLERATED_KEY: Final = "default_merge_tolerated"

#: The JSON keys of the conflict-resolution round (#2980). ``verify-tip`` adds
#: both, only when a move rejected as ``not_textually_clean`` can be reviewed
#: over its one resolution by ``cw review converge delta-confirm``;
#: ``delta-confirm`` adds the file list to its round report.
DELTA_CONFIRM_ELIGIBLE_KEY: Final = "delta_confirm_eligible"
RESOLUTION_FILES_KEY: Final = "resolution_files"
#: The file list of an autofix-only move (#3729), emitted instead of
#: ``resolution_files`` beside ``delta_confirm_eligible`` and in the round report.
AUTOFIX_FILES_KEY: Final = "autofix_files"


class ConvergenceError(CwError):
    """A converge-to-clean precondition failed (wrong sha, unread findings...).

    A :class:`~cw.exceptions.CwError`, so ``handle_errors`` renders it as a
    one-line message with no traceback.
    """

    __slots__ = ()


class RoundFinding(BaseModel):
    """One adjudicated MUST_FIX or SHOULD_FIX finding, as a round records it.

    ``outcome`` is the adjudication outcome (``fix``, ``reject``, ``defer`` or
    ``operator_action``); ``rationale`` is the adjudication rationale (blank is
    legal for ``fix``).
    """

    model_config = ConfigDict(frozen=True)

    severity: GatingSeverity
    file: str
    summary: str
    outcome: AdjudicationOutcome
    rationale: str = ""
    # #3039: an engine finding's fingerprint and rule. Both default to None and
    # are dropped from dumps, so a builtin RoundFinding is byte-identical.
    fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)
    rule_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # #3823: an evidence-gap hold (``operator_action`` + ``evidence_gap``). It is
    # held for the operator, not fixed, and the ledger carries it across a round.
    # Dropped when None, so every other finding dumps byte-identically.
    held: Literal["evidence_gap"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class HeldEntry(BaseModel):
    """An evidence-gap hold carried on the ledger until released (#3823).

    ``rationale`` is the unrun check the reviewer named, which the operator needs
    to run it. ``rule_id`` is the engine rule the gap was raised under, kept so a
    settle is judged by the same rule as a re-raise (a ``coverage.*`` or
    ``acceptance.*`` gap is never deferrable); it is dropped from dumps while
    empty, so a builtin entry and an old ledger are byte-identical. The entry
    leaves the ledger on a settle that applies, on a release of an
    ``operator_action`` stop that named it, or on a new epoch.
    """

    model_config = ConfigDict(frozen=True)

    identity: FindingIdentity
    rationale: str
    rule_id: str | None = Field(default=None, exclude_if=lambda v: v is None)


class SettledEntry(BaseModel):
    """A finding identity settled as reject/defer, so it never re-opens the loop.

    ``origin="adjudication"`` entries come from a round's reject/defer outcomes.
    ``origin="operator"`` entries come from ``operator_settle`` and carry the
    audit trail (``actor``, ``settled_at``, ``reviewed_sha``) of who silenced a
    recurring false positive, when, and against which sha.
    """

    model_config = ConfigDict(frozen=True)

    identity: FindingIdentity
    outcome: Literal["reject", "defer"]
    rationale: str
    round: int
    origin: Literal["adjudication", "operator"] = "adjudication"
    actor: str | None = None
    settled_at: str | None = None
    reviewed_sha: str | None = None
    # #3094: the built-in-shape debt key of a ``defer``, computed at settle time
    # from the verbatim summary (the ledger keeps no summary). Dropped when None,
    # so a pre-#3094 ledger dumps byte-identically.
    debt_key: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # The latest recorded round that raised this identity: the settling round,
    # moved forward each time a later round re-raises it. ``None`` is "unknown"
    # (an entry written before this field existed, or settled by an operator)
    # and counts as current, so a legacy defer is still filed. Dropped when None,
    # so a legacy ledger dumps byte-identically.
    last_seen_round: int | None = Field(default=None, exclude_if=lambda v: v is None)


class FixedEntry(BaseModel):
    """An identity a fix cycle was dispatched for, and the sha it was seen at."""

    model_config = ConfigDict(frozen=True)

    identity: FindingIdentity
    round: int
    reviewed_sha: str


class StopRelease(BaseModel):
    """One audited release of a stop (or reopening of a stopped ledger).

    ``cleared_held`` (#3823) is the held evidence-gap memory this release
    dropped, with each gap's unrun-check rationale, so an operator can see which
    unverified gap a release cleared. Dropped from dumps while empty, so a
    release that cleared nothing, and every older ledger, dumps byte-identically.
    """

    model_config = ConfigDict(frozen=True)

    at: str
    round: int
    reason: str
    cause: ReleaseCause
    sha: str
    cleared_held: list[HeldEntry] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )


class CleanShaRemap(BaseModel):
    """One audited move of ``last_clean_sha`` across a proven content-equal rebase.

    Written only by the ``repair_changelog_conflict`` recipe (#2921) after its
    tree-equality proof (#3375) and the post-push fence both pass. It records
    that *to_sha* carries the same branch content the review reviewed at
    *from_sha*, plus only the rebuilt CHANGELOG commit. ``rebased_sha`` is the
    head before that commit (equal to ``to_sha`` when none was made), and
    ``commits`` is the number of branch commits carried.
    """

    model_config = ConfigDict(frozen=True)

    at: str
    recipe: str
    from_sha: str
    rebased_sha: str
    to_sha: str
    commits: int


class ConfirmOverride(BaseModel):
    """One audited operator override of a dirty Claude confirm round (#2834).

    Written only by ``override_confirm_round`` when ``cw dev-queue approve
    --override-must-fix`` ships past a confirm park. The override converges the
    ledger without a clean review, so this record is what says so: the
    confirm round it marked clean, the sha the operator signed, who and why,
    and the status (and stop reason) it overrode. ``actor`` is ``""`` when the
    operator login could not be resolved; renderers print ``unknown``.
    """

    model_config = ConfigDict(frozen=True)

    at: str
    round: int
    reviewed_sha: str
    actor: str
    reason: str
    prior_status: LedgerStatus
    prior_stop_reason: str | None = None
    identities: list[FindingIdentity]


class LedgerReset(BaseModel):
    """A recoverable snapshot retained when init replaces a stale ledger."""

    model_config = ConfigDict(frozen=True)

    at: str
    reason: str
    previous_ledger: dict[str, object]


class ConfirmFailure(BaseModel):
    """One confirm-backend outage recorded against a candidate sha.

    ``candidate_sha`` (the ledger's ``awaiting_confirm_sha``) and ``round``
    (``len(rounds)`` at the failure) together with ``cause`` key the consecutive
    count (R26): the run resets when any of the three changes.
    """

    model_config = ConfigDict(frozen=True)

    at: str
    cause: str
    detail: str
    backend: str
    candidate_sha: str
    round: int


class SettleTarget(BaseModel):
    """One finding an operator asks ``operator_settle`` to silence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: GatingSeverity
    file: str
    summary: str
    # #3039: the engine fingerprint an operator settles by, copied from
    # `converge status`'s settle_payload. None for a builtin target.
    fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("file", "summary")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        if not value.strip():
            msg = f"settle target field must be non-blank (got {value!r})"
            raise ValueError(msg)
        return value


class UnmatchedTarget(BaseModel):
    """A settle target the ledger has never recorded, with its nearest neighbour."""

    model_config = ConfigDict(frozen=True)

    target: SettleTarget
    nearest: FindingIdentity | None = None


class OperatorSettleReport(BaseModel):
    """What ``operator_settle`` did: entries written, targets refused, releasable."""

    settled: list[SettledEntry]
    unmatched: list[UnmatchedTarget]
    releasable: bool


class RoundRecord(BaseModel):
    """The counts of one recorded review round.

    ``shard_count``/``shards_reviewed`` (#2864) say how many shards a sharded
    confirm round's diff was split into and how many every role reviewed. An
    unsharded round is one shard, reviewed: the defaults, so a ledger written
    before #2864 loads unchanged and ``schema_version`` stays 1.

    ``basis`` (#4112, RFC 0022 R1) is the review basis a built-in roster
    ``loop`` round echoed back from ``cw review converge basis``: full, or delta
    over the prior round. The codex lane derives and stores it in-process
    instead (#4114). Engine rounds keep ``engine_review.basis`` instead and
    leave this None. ``unread`` is true when the round lost findings unread (a
    failed reviewer role, an unreviewed shard, a rejected MUST_FIX); the next
    basis reads it to refuse a delta over an incomplete prior round. Both are
    dropped from dumps while unset, so ``schema_version`` stays 1.

    ``engine`` (#3042) is true on a ``loop`` round whose verdict came from the
    repo review engine alone (every ``agents_run`` role is ``ENGINE_ROLE``).
    It is additive and dropped from dumps while false, like
    ``ConvergenceLedger.confirm_overrides``, so a round recorded before #3042
    (or by any other lane) loads as ``False`` and serializes byte-identically.
    """

    model_config = ConfigDict(frozen=True)

    round: int
    kind: RoundKind
    backend: str
    reviewed_sha: str
    new_accepted: int
    new_fix: int
    new_operator_action: int
    new_settled: int
    resurfaced_settled: int
    clean: bool
    roster: list[str]
    recorded_at: str
    shard_count: int = 1
    shards_reviewed: int = 1
    engine: bool = Field(default=False, exclude_if=lambda v: not v)
    engine_review: EngineRoundRecord | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # #3823: evidence-gap holds this round raised. Not counted in new_accepted;
    # dropped while 0, so a held-free round dumps byte-identically.
    new_held: int = Field(default=0, exclude_if=lambda v: v == 0)
    # Fixes the engine actually dispatched from this confirm round. FixedEntry
    # retains only the first round, so it cannot distinguish a current fix
    # decision from a historical one for a resurfacing identity.
    repair_identities: list[FindingIdentity] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    # Optional provenance for newly recorded blocking confirmations. Legacy
    # rounds remain readable, but cannot authorize a guarded repair.
    verdict_sha256: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    # #4112 (RFC 0022 R1): the built-in basis; see the class docstring.
    basis: EngineRoundBasis | None = Field(default=None, exclude_if=lambda v: v is None)
    unread: bool = Field(default=False, exclude_if=lambda v: not v)


class FrozenCounts(BaseModel):
    """The cycle-0 review counts, frozen from the first verdict round.

    A suppression or a fix is not a re-discovery, so these keep saying what the
    first full review originally found.
    """

    model_config = ConfigDict(frozen=True)

    must_fix_initial: int
    should_fix: int
    agents_run: int
    rejected_count: int = 0
    rejected_count_by_severity: dict[str, int] = Field(default_factory=dict)


class ConvergenceLedger(BaseModel):
    """The whole persisted state of one converge-to-clean review.

    Keyed by ``(ticket_id, fork_point)``. Persisted at
    ``<worktree>/.cw/review-convergence.json`` by :mod:`~cw.review_convergence
    ._store`. The engine functions return updated copies and never mutate one.

    ``diff_base`` is the review diff base (#2800): ``git merge-base
    origin/<default> HEAD``, pinned by ``cw review converge diff-base`` (or the
    codex-lane gate) and read by ``cw review confirm``, so the loop rounds,
    ``consolidate --base`` and the confirm round all diff from one value. It is
    never part of the key: a merge of the default branch moves it and leaves
    ``fork_point`` alone. ``None`` on a ledger written before #2800 (and on a
    fresh one until the first pin); ``schema_version`` stays 1.

    ``clean_sha_remaps`` (#2921) audits each move of ``last_clean_sha`` made by
    the ``repair_changelog_conflict`` recipe after a proven content-equal
    rebase. It is additive, defaults to ``[]``, and leaves ``rounds[]`` alone.

    ``confirm_overrides`` (#2834) audits each operator override of a dirty
    Claude confirm round (``override_confirm_round``). It is additive and
    dropped from dumps while empty, so a ledger with no override serializes
    byte-identically and ``schema_version`` stays 1.

    A round's ``engine`` flag (#3042) marks a ``loop`` round the repo review
    engine ran; a confirm round recorded right after such a clean round is
    routed by ``route_engine_confirm`` (park, defer or clean) instead of the
    fix loop. The flag is additive, so ``schema_version`` stays 1.

    ``loop_backend`` is the backend of the lane that last ran ``init`` on the
    ledger: a later ``init`` from another lane restamps it (#4231), so it names
    the current lane, not necessarily the one that ran every round. Ask
    :meth:`ran_loop_backend` whether a backend ran a loop round.
    """

    schema_version: Literal[1] = 1
    ticket_id: str
    fork_point: str
    diff_base: str | None = None
    convergence: Literal["clean"] = "clean"
    max_cycles: int
    loop_backend: str
    confirm_backend: ConfirmBackend
    confirm_not_independent: bool = False
    stall_window: int = STALL_WINDOW
    checkpoint_3a_sha: str
    frozen: FrozenCounts | None = None
    rounds: list[RoundRecord] = Field(default_factory=list)
    settled: list[SettledEntry] = Field(default_factory=list)
    fixed: list[FixedEntry] = Field(default_factory=list)
    confirm_failures: list[ConfirmFailure] = Field(default_factory=list)
    awaiting_confirm_sha: str | None = None
    last_clean_sha: str | None = None
    clean_sha_remaps: list[CleanShaRemap] = Field(default_factory=list)
    confirm_overrides: list[ConfirmOverride] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    # #3823: evidence-gap holds carried across rounds until a release or settle.
    # Dropped while empty, so a held-free ledger dumps byte-identically.
    held: list[HeldEntry] = Field(default_factory=list, exclude_if=lambda v: not v)
    epoch_start_round: int = 0
    window_start_round: int = 0
    fix_cycles_used: int = 0
    status: LedgerStatus = LEDGER_STATUS_IN_PROGRESS
    stop_reason: str | None = None
    stop_identities: list[FindingIdentity] = Field(default_factory=list)
    releases: list[StopRelease] = Field(default_factory=list)
    reset_history: list[LedgerReset] = Field(default_factory=list)

    def ran_loop_backend(self, backend: str) -> bool:
        """True when *backend* is the stamped loop backend or ran a ``loop`` round."""
        return self.loop_backend == backend or any(
            r.kind == "loop" and r.backend == backend for r in self.rounds
        )


class RoundInput(BaseModel):
    """The ``record-round`` request envelope: a round with a verdict or findings."""

    model_config = ConfigDict(extra="forbid")

    kind: RecordableRoundKind
    backend: str
    reviewed_sha: str
    roster: list[str] = Field(default_factory=list)
    verdict: ReviewVerdict | None = None
    findings: list[RoundFinding] | None = None
    # #4112: the echoed ``cw review converge basis`` output. Its extra keys
    # (next_action, head) are ignored by EngineRoundBasis.
    basis: EngineRoundBasis | None = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> RoundInput:
        if (self.verdict is None) == (self.findings is None):
            msg = "exactly one of 'verdict' or 'findings' is required"
            raise ValueError(msg)
        return self


class UnreadFindings(BaseModel):
    """What a verdict lost unread: the guard input of ``record_round`` (R29).

    ``rejected_must_fix`` and ``discarded_run_failures`` count findings the
    consolidator or a reviewer failure threw away unread; ``failed_roles`` names
    the reviewer roles that failed outright and so never reviewed at all.
    ``unreviewed_shards`` (#2864) counts the shards of a sharded round that
    some role did not review.
    """

    model_config = ConfigDict(frozen=True)

    rejected_must_fix: int = 0
    discarded_run_failures: int = 0
    failed_roles: tuple[str, ...] = ()
    unreviewed_shards: int = 0

    @property
    def any(self) -> bool:
        """True when anything was lost unread."""
        return bool(
            self.rejected_must_fix
            or self.discarded_run_failures
            or self.failed_roles
            or self.unreviewed_shards
        )

    @property
    def coverage_gap(self) -> bool:
        """True when part of the diff was never read (#2880).

        A failed reviewer role or an unreviewed shard means some of the diff
        got no review at all. ``rejected_must_fix`` and ``discarded_run_failures``
        are excluded: they count findings lost from a diff that WAS read, which
        is a different loss and not a gap in what was reviewed.
        """
        return bool(self.failed_roles or self.unreviewed_shards)


class RoundReport(BaseModel):
    """The result of recording a round (or a confirm-backend failure).

    ``reason`` is the ledger's ``stop_reason`` for a ``stop_*`` decision from
    ``record_round``, the confirm ``cause`` for the two confirm stops, and
    ``None`` otherwise. ``history`` is the ``new_accepted`` count of each round
    since ``epoch_start_round``, oldest first. ``next_fix_cycle`` is the number
    of the fix cycle a ``continue`` just dispatched (the post-increment
    ``fix_cycles_used``), and ``fix_cycles_used + 1`` for every other decision.
    """

    decision: Decision
    reason: str | None = None
    round: int
    new_accepted: int
    new_settled: int = 0
    resurfaced_settled: int = 0
    fix_cycles_used: int
    next_fix_cycle: int
    history: list[int]
    confirm_not_independent: bool = False


class TipVerdict(BaseModel):
    """The strict final-sha acceptance rule's answer (R22).

    ``tip_check_fetch_failed`` (#2910) keeps ``decision: rereview_required``
    (the tip is not accepted), but it is not a review problem: a review round
    cannot cure it, and its release is a re-run of finalize once the fetch
    works.
    """

    model_config = ConfigDict(frozen=True)

    decision: TipDecision
    reason: TipReason | None = None


class Reconciled(NamedTuple):
    """Return type of ``reconcile_ledger_for_init``.

    ``default_merge_tolerated`` is true only when a converged ledger was kept
    although HEAD moved past its clean sha by tolerated merges only (#2861).
    """

    ledger: ConvergenceLedger
    reset_reason: str | None
    released: StopRelease | None
    default_merge_tolerated: bool = False
