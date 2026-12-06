"""The opt-in worker profile block of a client or lane (RFC 0022 P1, #4104).

``ClientConfig.worker_profile`` and ``LaneConfig.worker_profile`` take a
:class:`WorkerProfile`. Presence of the block is the opt-in; ``None`` (or an
absent key) keeps today's behavior. Validation is structural only: no
declared-server check and no file read. :mod:`cw.worker_profile` resolves the
effective profile for a lane and harness.

This module is a pure-pydantic DAG leaf. ``cw.models.client`` and
``cw.models.orchestrator_config.lane`` import it by submodule path; it is not
re-exported from ``cw.models``.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator


class WorkerProfile(BaseModel):
    """Opt-in ceiling on what a worker session loads (RFC 0022 P1, #4104).

    The bound roles' MCP servers and claude-native plugins are always in the
    set; ``extra_mcp_servers`` and ``extra_plugins`` name more. Entries are
    stripped, non-blank and not duplicated. A lane's block replaces the
    client's wholesale.
    """

    model_config = ConfigDict(extra="forbid")

    extra_mcp_servers: list[str] = Field(default_factory=list)
    extra_plugins: list[str] = Field(default_factory=list)

    @field_validator("extra_mcp_servers", "extra_plugins")
    @classmethod
    def _check_extras(cls, value: list[str], info: ValidationInfo) -> list[str]:
        names: list[str] = []
        for entry in value:
            name = entry.strip()
            if not name:
                msg = f"{info.field_name} entry {entry!r} is blank"
                raise ValueError(msg)
            if name in names:
                msg = f"{info.field_name} entry {name!r} is duplicated"
                raise ValueError(msg)
            names.append(name)
        return names
