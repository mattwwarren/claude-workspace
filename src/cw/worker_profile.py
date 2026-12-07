"""Resolve a client's worker profile for a lane and harness (RFC 0022 P1, #4104).

One pure function, :func:`resolve_worker_profile`. It reads only the
:class:`~cw.models.client.ClientConfig` it is handed: no lock, no I/O, no
logging and no harness capability knowledge.

The result is a ceiling, never a grant. Its consumer is
:mod:`cw.worker_profile_launch` (RFC 0022 P3, #4106), which narrows a
claude-native worker spawn's MCP servers to it. The codex and opencode argv
builders do not import this module, so codex turns keep their MCP disablement
whatever the profile lists.

Rules, in order:

1. The effective block is the lane's ``worker_profile`` when that lane is
   declared and carries one, otherwise the client's, otherwise none (the
   result is then ``None``: today's behavior). A lane block opts the lane in
   even when the client has none, and replaces the client's wholesale.
2. An unknown harness string resolves to empty sets. ``local`` parses and
   takes the extras; its role-derived part is empty because no realization
   exists for it (``McpRealization`` rejects ``local``).
3. Each bound role, in :class:`~cw.models.bindings.Role` order, contributes its
   realization's ``server`` for the harness to ``mcp_servers`` and its
   ``plugin_id`` to ``plugins``. A ``cli`` role, or a role with no realization
   for the harness, contributes nothing.
4. The block's ``extra_mcp_servers`` and ``extra_plugins`` follow, and each
   tuple is de-duplicated keeping the first occurrence.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from cw.models.bindings import Harness, Role

if TYPE_CHECKING:
    from cw.models.bindings import RoleBinding
    from cw.models.client import ClientConfig
    from cw.models.worker_profile import WorkerProfile


class SkillSource(StrEnum):
    """Where a profiled worker's skills come from. Closed; one member (D-P2)."""

    REPO_CLAUDE = "repo_claude"  # the repo's own .claude/ skills


class ResolvedWorkerProfile(BaseModel):
    """The MCP servers, plugins and skill sources a profiled worker may load."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mcp_servers: tuple[str, ...] = ()
    plugins: tuple[str, ...] = ()
    skill_sources: tuple[SkillSource, ...] = (SkillSource.REPO_CLAUDE,)


def effective_worker_profile(
    client: ClientConfig, lane: str | None
) -> WorkerProfile | None:
    """The lane's block when present, otherwise the client's, otherwise None.

    The shared block selector for the resolver and for ``cw doctor`` (RFC 0022 P2).
    The synthetic ``default`` lane of ``client.effective_lanes`` is not in
    ``client.lanes``, so it matches nothing and falls back to the client block.
    """
    for declared in client.lanes:
        if declared.name == lane:
            if declared.worker_profile is not None:
                return declared.worker_profile
            break
    return client.worker_profile


def _unique(items: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def resolve_worker_profile(
    client: ClientConfig, lane: str | None, harness: str
) -> ResolvedWorkerProfile | None:
    """Return the resolved profile for *lane* on *harness*, or None for none.

    *lane* ``None`` or an undeclared name uses the client block. See the
    module docstring for the derivation rules.
    """
    profile = effective_worker_profile(client, lane)
    if profile is None:
        return None
    try:
        parsed = Harness(harness)
    except ValueError:
        return ResolvedWorkerProfile()
    servers: list[str] = []
    plugins: list[str] = []
    for role in Role:
        binding: RoleBinding | None = getattr(client.bindings, role.value)
        if binding is None:
            continue
        realization = (binding.mcp or {}).get(parsed)
        if realization is None:
            continue
        if realization.server is not None:
            servers.append(realization.server)
        if realization.plugin_id is not None:
            plugins.append(realization.plugin_id)
    return ResolvedWorkerProfile(
        mcp_servers=_unique([*servers, *profile.extra_mcp_servers]),
        plugins=_unique([*plugins, *profile.extra_plugins]),
    )
