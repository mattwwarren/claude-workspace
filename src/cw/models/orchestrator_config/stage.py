"""Per-stage executor and pipeline configuration (RFC 0005 A1, dormant).

``StageExecutorConfig`` and ``StagePipelineConfig``. Depends on
``cw.models.orchestrator_config.constants`` (backend names, the pinned logger
name) and ``cw.models.enums``.
"""

from __future__ import annotations

import logging
from typing import ClassVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from cw.models.enums import (
    DEFAULT_FIX_SANDBOX_MODE,
    DEFAULT_REVIEWER_SANDBOX_MODE,
    ReasoningEffort,
    SandboxMode,
    Stage,
)
from cw.models.orchestrator_config.constants import (
    _LOGGER_NAME,
    CLAUDE_NATIVE_BACKEND,
    CODEX_BACKEND,
    REMOVED_BACKENDS,
)
from cw.models.runtime_capabilities import normalize_runtime_capabilities

# Retired stage-executor keys already warned about in this process (#3995): the
# warning fires once per process, not once per validated stage.
_WARNED_RETIRED_STAGE_KEYS: set[str] = set()


class ModelPrice(BaseModel):
    """Operator-supplied USD-per-million-token prices for one model (#3063, R3).

    No price table ships with cw: prices change and cw cannot know the
    operator's contract. ``cached_input_usd_per_mtok`` prices the cached part
    of the input (a subset of it, not an addition), and reasoning tokens are a
    subset of output so they have no price of their own.
    """

    model_config = ConfigDict(extra="forbid")

    input_usd_per_mtok: float = Field(ge=0)
    cached_input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)


class StageExecutorConfig(BaseModel):
    """Executor configuration for a single pipeline stage (RFC 0005 A1, dormant)."""

    model_config = ConfigDict(extra="forbid")

    backend: str = CLAUDE_NATIVE_BACKEND
    model: str | None = None
    # Operator price map (#3063, RFC 0018 C4), keyed by the exact configured
    # model string. Empty by default: no price table ships, and a model with no
    # entry records tokens only (that is not the unavailable marker). Used to
    # fill Session.cost_breakdown, never Session.cost_usd. Resolved like
    # `model`: a lane's stage config replaces the client's wholesale.
    model_prices: dict[str, ModelPrice] = Field(default_factory=dict)
    # Codex-only: pinned as `-c model_reasoning_effort=<value>` on every codex
    # reviewer and fix invocation, which beats ~/.codex/config.toml. Defaults
    # to "high" (#1711 R1: a reviewer's failure mode is a missed MUST_FIX, so
    # depth beats token savings) -- a starting position, not a benchmarked
    # optimum. Explicit null unpins it: codex's built-in default effort applies,
    # since the lean profile ignores the operator's config.toml (#1711).
    # Resolved like `model`: a lane's stage config replaces the client's
    # wholesale (resolve_executor_config), so a lane omitting it gets high.
    reasoning_effort: ReasoningEffort | None = ReasoningEffort.HIGH
    # Codex-only (#1767): the `--sandbox` mode of each codex role, read from
    # the REVIEW stage config (the reviewer and the fix loop share it but have
    # opposite defaults, hence two fields). Reviewer defaults to read-only (a
    # reviewer reports, it does not repair) and the capability probe follows
    # it; the fix loop defaults to workspace-write and may not be read-only
    # (it would silently no-op every fix). Non-nullable: an unpinned sandbox
    # would leave it to ~/.codex/config.toml. Resolved like `model`: a lane's
    # stage config replaces the client's wholesale, so a lane omitting them
    # gets these defaults, not the client's values.
    reviewer_sandbox_mode: SandboxMode = DEFAULT_REVIEWER_SANDBOX_MODE
    fix_sandbox_mode: SandboxMode = DEFAULT_FIX_SANDBOX_MODE
    # Runtime-capability slugs this runner declares (#3790). REVIEW-only, and
    # operator-owned: read from clients.yaml, never from the PR branch. A row
    # whose REVIEW runner lacks a capability its engine requires is parked
    # before claim. Resolved like `model`: a lane's stage config replaces the
    # client's wholesale, so a lane without this key declares none.
    runtime_capabilities: list[str] = Field(default_factory=list)
    # FINALIZE-only (#3940): opt a lane's PRs in to review-monitor. By default
    # cw leads a non-claude-native FINALIZE PR body with the review-monitor
    # exclude marker, so discovery and the Step 0.6 listing skip it; true
    # leaves the marker off. Resolved like `model`: a lane's finalize block
    # replaces the client's wholesale, opt-in included.
    review_monitor_opt_in: StrictBool = False

    # Keys that only the removed local executor read (#3995). Stripped with one
    # warning per process so an existing opencode config keeps loading.
    _RETIRED_KEYS: ClassVar[frozenset[str]] = frozenset({"endpoint"})

    @model_validator(mode="before")
    @classmethod
    def _strip_retired_endpoint(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        present = sorted(cls._RETIRED_KEYS & set(data))
        if not present:
            return data
        kept = {key: value for key, value in data.items() if key not in present}
        fresh = [key for key in present if key not in _WARNED_RETIRED_STAGE_KEYS]
        if fresh:
            _WARNED_RETIRED_STAGE_KEYS.update(fresh)
            logging.getLogger(_LOGGER_NAME).warning(
                "stage executor: ignoring retired setting(s) %s -- the local"
                " executor was removed (#3995); delete them from clients.yaml",
                ", ".join(fresh),
            )
        return kept

    @field_validator("backend")
    @classmethod
    def _reject_removed_backend(cls, value: str) -> str:
        removed = REMOVED_BACKENDS.get(value)
        if removed is not None:
            raise ValueError(removed)
        return value

    @field_validator("runtime_capabilities")
    @classmethod
    def _check_runtime_capabilities(cls, value: list[str]) -> list[str]:
        return normalize_runtime_capabilities(
            value, field="pipeline.executors.review.runtime_capabilities"
        )

    @field_validator("model_prices")
    @classmethod
    def _model_price_keys_non_empty(
        cls, prices: dict[str, ModelPrice]
    ) -> dict[str, ModelPrice]:
        if any(not key.strip() for key in prices):
            msg = "model_prices keys must be non-empty model names"
            raise ValueError(msg)
        return prices

    @model_validator(mode="after")
    def _reasoning_effort_codex_only(self) -> StageExecutorConfig:
        # Loud rather than silently ignored: no other backend reads it, so a
        # value here would look pinned while changing nothing.
        # model_fields_set, not the value: the high default rides on every
        # stage config, including claude-native ones that never read it.
        if (
            "reasoning_effort" in self.model_fields_set
            and self.reasoning_effort is not None
            and self.backend != CODEX_BACKEND
        ):
            msg = (
                "reasoning_effort is only honored by the codex backend "
                f"(got backend={self.backend!r})"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _review_monitor_opt_in_not_claude_native(self) -> StageExecutorConfig:
        # A claude-native FINALIZE PR is never excluded, so there is nothing
        # to opt in to; loud rather than silently ignored.
        if self.review_monitor_opt_in and self.backend == CLAUDE_NATIVE_BACKEND:
            msg = (
                "review_monitor_opt_in only applies to a non-claude-native "
                f"finalize executor (got backend={self.backend!r}): "
                "claude-native PRs are always eligible for review-monitor"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _sandbox_modes_codex_only(self) -> StageExecutorConfig:
        # As for reasoning_effort, but the defaults are non-null, so an
        # explicit value equal to its default changes nothing and is allowed.
        if self.backend == CODEX_BACKEND:
            return self
        for field, default in _SANDBOX_MODE_DEFAULTS.items():
            if field in self.model_fields_set and getattr(self, field) != default:
                msg = (
                    f"{field} is only honored by the codex backend "
                    f"(got backend={self.backend!r})"
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _sandbox_modes_keep_the_report_fix_boundary(self) -> StageExecutorConfig:
        if self.reviewer_sandbox_mode is SandboxMode.WORKSPACE_WRITE:
            msg = (
                "reviewer_sandbox_mode must remain read-only until reviewer "
                "mutations are audited and reversible"
            )
            raise ValueError(msg)
        if self.fix_sandbox_mode is SandboxMode.READ_ONLY:
            msg = (
                "fix_sandbox_mode must not be read-only: the fix loop edits "
                "files, so a read-only sandbox would silently no-op every fix"
            )
            raise ValueError(msg)
        return self


# Field name -> default, for the codex-only check above.
_SANDBOX_MODE_DEFAULTS: dict[str, SandboxMode] = {
    "reviewer_sandbox_mode": DEFAULT_REVIEWER_SANDBOX_MODE,
    "fix_sandbox_mode": DEFAULT_FIX_SANDBOX_MODE,
}


class StagePipelineConfig(BaseModel):
    """Per-client (or per-lane) pipeline configuration (RFC 0005 A1, dormant)."""

    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(
        default_factory=lambda: [Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
    )
    executors: dict[Stage, StageExecutorConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _stages_unique(self) -> StagePipelineConfig:
        if len(self.stages) != len(set(self.stages)):
            msg = "pipeline stages must be unique"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _runtime_capabilities_review_only(self) -> StagePipelineConfig:
        # Loud rather than silently ignored: only the REVIEW claim gate reads
        # runtime_capabilities, so a value on any other stage would look
        # declared while changing nothing. StageExecutorConfig cannot see its
        # own stage, so the check lives here.
        for stage, executor in self.executors.items():
            if stage is not Stage.REVIEW and executor.runtime_capabilities:
                msg = (
                    "runtime_capabilities is only honored on the review stage "
                    f"(got stage={stage.value!r})"
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _review_monitor_opt_in_finalize_only(self) -> StagePipelineConfig:
        # Only the FINALIZE PR-body writer reads review_monitor_opt_in, so a
        # True on any other stage would look set while changing nothing.
        for stage, executor in self.executors.items():
            if stage is not Stage.FINALIZE and executor.review_monitor_opt_in:
                msg = (
                    "review_monitor_opt_in is only honored on the finalize stage "
                    f"(got stage={stage.value!r})"
                )
                raise ValueError(msg)
        return self
