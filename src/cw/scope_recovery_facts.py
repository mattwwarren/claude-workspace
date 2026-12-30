"""The live reader of the plan scope drift recovery facts (#4042).

Lives outside ``cw.dev_queue`` so that package imports no executor: the
recovery and binding commands inject :func:`read_recovery_facts`. Every call
reloads the client and resolves both backends, so a view and a locked
transition each see the current configuration.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import yaml

from cw.config import get_client
from cw.dev_queue.scope_recovery_state import (
    RecoveryFacts,
    load_park_session,
    park_episode,
)
from cw.exceptions import CwError
from cw.executor import resolve_executor_config, resolve_pipeline_stages
from cw.models import Stage

if TYPE_CHECKING:
    from cw.models import TicketTask


def read_recovery_facts(task: TicketTask) -> RecoveryFacts:
    """Read the client, lane backends and parking session of *task*'s park.

    An unknown client or unreadable configuration gives ``client=None``, which
    every recovery guard refuses.
    """
    record = load_park_session(park_episode(task).session_id)
    try:
        client = get_client(task.client)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        return RecoveryFacts(None, [], record.session, record.archived, "", "")
    return RecoveryFacts(
        client=client,
        stages=resolve_pipeline_stages(task, client),
        session=record.session,
        session_archived=record.archived,
        plan_backend=resolve_executor_config(Stage.PLAN, task, client).backend,
        impl_backend=resolve_executor_config(Stage.IMPL, task, client).backend,
    )
