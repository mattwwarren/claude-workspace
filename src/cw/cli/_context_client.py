"""The client a worktree command runs for (#4601).

``cw post-comment`` and ``cw ticket snapshot`` run inside a dispatched worktree,
where ``.claude/cw-context.json`` names the client. Unlike
``cw.cli._base._resolve_client`` there is no first-client default: a guess would
post or record against the wrong tracker.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from cw.config import get_client
from cw.exceptions import CwError

if TYPE_CHECKING:
    from cw.models import ClientConfig

_CONTEXT_CLIENT_KEY = "client"


def resolve_context_client(
    client_name: str | None, context: dict[str, object] | None
) -> ClientConfig:
    """``-c``, else ``client`` from cw-context.json; a usage error otherwise."""
    name = client_name
    if name is None and context is not None:
        ctx_client = context.get(_CONTEXT_CLIENT_KEY)
        name = ctx_client if isinstance(ctx_client, str) and ctx_client else None
    if name is None:
        msg = "no client: pass -c/--client or run from a cw worktree"
        raise click.UsageError(msg)
    try:
        return get_client(name)
    except CwError as exc:
        raise click.UsageError(str(exc)) from exc
