"""The ``cw signal-stop`` Stop-hook backstop.

Extracted verbatim from ``cw.cli.sessions`` (module-size split): the Stop-hook
handler and its headless-resolution helpers are a separate concern from the
session lifecycle commands. Wired in via ``.claude/settings.local.json``
written by spawn into each dispatched session's worktree; see
:func:`signal_stop` for the full contract (GitHub #133, #147, #151, #176).

It was split out of a single ``cli/stop_hook.py`` module (#2496); every
``from cw.cli.stop_hook import X`` site is preserved here via re-exports, and
importing this package imports ``command``, which registers ``signal-stop``
on ``main``. Submodules, in dependency order:

- ``_constants`` -- reason and key constants, the #4034
  :class:`StopEarlyReturn` reasons, and the pinned :data:`_LOGGER_NAME`.
  Imports from no sibling.
- ``payload`` -- stdin payload and ``cw-context.json`` resolution; logs each
  identity-less early return (#4034). Imports ``_constants``.
- ``early_return`` -- the #4034 early-return audit trail
  (:func:`record_stop_early_return`, :class:`StopIdentity`). Imports
  ``_constants``, plus ``cw.events`` and ``cw.models``.
- ``transcripts`` -- transcript-candidate discovery shared by ``park`` and
  ``continuation`` (#3623). Imports from no sibling.
- ``park`` -- the #2135 abandoned-exit park. Imports ``transcripts``.
- ``agent_stamp`` -- ``agent_spawn_stamp`` snapshot and clear. Imports
  ``_constants``.
- ``sentinel`` -- headless sentinel parse, scope check, reconstruction and
  emit-door harvest, plus :class:`_PreparedSentinel` and the pre-lock
  prepare / in-lock resolve split (#2566). Imports ``_constants``.
- ``staged_emit`` -- staged ``cw result emit`` bookkeeping. Imports
  ``_constants``.
- ``headless`` -- :class:`_HeadlessResolution` and the headless resolution.
  Imports ``sentinel``, ``park`` and ``staged_emit``.
- ``continuation`` -- the #2348 Stop-hook auto-continuation for a no-sentinel
  headless turn: the qualifying gates, the capped dev-queue counter and the
  ``block`` decision on stdout. Imports ``_constants`` and ``transcripts``
  only (plus ``cw.dev_queue``, ``cw.reconcile``, ``cw.events``).
- ``gate_wait`` -- the #4267 uncapped ``block`` decision while a gate job is
  live in the worktree. Imports ``staged_emit`` (plus ``cw.gate_job_marker``).
- ``usage_prepare`` -- the claude-native transcript usage read (#4101): finds
  the main and subagent transcripts, calls ``cw.claude_usage`` and logs the
  unavailable warning. Imports ``_constants`` and ``transcripts``.
- ``locked`` -- the ``sessions_lock`` window, its typed :class:`_StopSkipped`
  result, the lockless session snapshot (:func:`_peek_session_for_stop`) used
  by the pre-lock sentinel step (#2566) and the #4034 origin lookup, and the
  lockless usage step (#4101) that precedes the lock; the only submodule that
  imports ``sessions_lock`` or ``load_state``. Imports ``_constants``,
  ``headless``, ``sentinel`` and ``usage_prepare``.
- ``idle_teammates`` -- the #4597 rule that counts teammates whose turn has
  ended as drained, from two job-state reads. Imports ``_constants``,
  ``locked`` and ``staged_emit`` (plus ``cw.native_daemon``).
- ``command`` -- the ``signal-stop`` click command and its post-lock actions.
  Imports ``_constants``, ``payload``, ``agent_stamp``, ``staged_emit``,
  ``early_return``, ``locked``, ``idle_teammates``, ``continuation`` and
  ``gate_wait``.

Every submodule logs under the pinned name ``cw.cli.stop_hook`` (never
``__name__``), so the emitted logger name is unchanged by the split.

A test that monkeypatches a module global the code reads
(``get_native_daemon_client``, ``load_state``, ``emit_result_locked``, ...)
must target the submodule that owns the reading function: this package
re-exports only its own names, so a patch on its namespace raises
``AttributeError`` instead of silently not intercepting.
"""

from __future__ import annotations

import logging

from cw.cli.stop_hook._constants import (
    _LOGGER_NAME,
    _SENTINEL_UNROUTABLE_PAGED_KEY,
    _SENTINEL_UNROUTABLE_REASON,
    _STAGED_ROUTE_RESCUED_KEY,
    _STAGED_ROUTE_TASK_ALREADY_TERMINAL_KEY,
    MAX_STOP_CONTINUATIONS,
    STOP_CONTINUATION_NUDGE,
    StopEarlyReturn,
)
from cw.cli.stop_hook.agent_stamp import (
    _agent_spawn_stamp_is_clear,
    _clear_agent_spawn_stamp,
    _snapshot_agent_spawn_stamp,
)
from cw.cli.stop_hook.command import (
    _build_completed_payload,
    _handle_unrouted_stop,
    _page_sentinel_unroutable,
    _sentinel_unroutable,
    signal_stop,
)
from cw.cli.stop_hook.continuation import (
    _claim_stop_continuation,
    _turn_ended_in_tool_error,
    maybe_continue_headless_turn,
)
from cw.cli.stop_hook.early_return import (
    StopIdentity,
    build_stop_identity,
    record_stop_early_return,
)
from cw.cli.stop_hook.headless import (
    _HeadlessResolution,
    _resolve_and_complete_headless_session,
)
from cw.cli.stop_hook.locked import (
    _impl_branch_verdicts_before_lock,
    _LockedStop,
    _peek_session_for_stop,
    _prepare_sentinel_before_lock,
    _prepare_usage_before_lock,
    _resolve_stop_under_lock,
    _StopSkipped,
)
from cw.cli.stop_hook.park import (
    _armed_running_task,
    _park_if_abandoned,
    _sentinel_frame_follows_marker,
)
from cw.cli.stop_hook.payload import (
    _read_stop_hook_payload,
    _resolve_signal_stop_context,
)
from cw.cli.stop_hook.sentinel import (
    _handle_headless_no_sentinel,
    _harvest_last_result_through_door,
    _parse_headless_sentinel,
    _prepare_headless_sentinel,
    _PreparedSentinel,
    _reconstruct_emitted_sentinel,
    _resolve_headless_sentinel,
    _verify_headless_scope,
)
from cw.cli.stop_hook.staged_emit import (
    _clear_staged_emit_result_marker,
    _maybe_clear_staged_emit_result,
    _maybe_stamp_sentinel_unroutable_paged,
    _peek_staged_emit_result,
    _restore_staged_route_outcome,
    _sentinel_unroutable_already_paged,
    _stamp_staged_route_outcome,
)
from cw.cli.stop_hook.usage_prepare import _prepare_claude_usage

logger = logging.getLogger(_LOGGER_NAME)

__all__ = [
    "MAX_STOP_CONTINUATIONS",
    "STOP_CONTINUATION_NUDGE",
    "_SENTINEL_UNROUTABLE_PAGED_KEY",
    "_SENTINEL_UNROUTABLE_REASON",
    "_STAGED_ROUTE_RESCUED_KEY",
    "_STAGED_ROUTE_TASK_ALREADY_TERMINAL_KEY",
    "StopEarlyReturn",
    "StopIdentity",
    "_HeadlessResolution",
    "_LockedStop",
    "_PreparedSentinel",
    "_StopSkipped",
    "_agent_spawn_stamp_is_clear",
    "_armed_running_task",
    "_build_completed_payload",
    "_claim_stop_continuation",
    "_clear_agent_spawn_stamp",
    "_clear_staged_emit_result_marker",
    "_handle_headless_no_sentinel",
    "_handle_unrouted_stop",
    "_harvest_last_result_through_door",
    "_impl_branch_verdicts_before_lock",
    "_maybe_clear_staged_emit_result",
    "_maybe_stamp_sentinel_unroutable_paged",
    "_page_sentinel_unroutable",
    "_park_if_abandoned",
    "_parse_headless_sentinel",
    "_peek_session_for_stop",
    "_peek_staged_emit_result",
    "_prepare_claude_usage",
    "_prepare_headless_sentinel",
    "_prepare_sentinel_before_lock",
    "_prepare_usage_before_lock",
    "_read_stop_hook_payload",
    "_reconstruct_emitted_sentinel",
    "_resolve_and_complete_headless_session",
    "_resolve_headless_sentinel",
    "_resolve_signal_stop_context",
    "_resolve_stop_under_lock",
    "_restore_staged_route_outcome",
    "_sentinel_frame_follows_marker",
    "_sentinel_unroutable",
    "_sentinel_unroutable_already_paged",
    "_snapshot_agent_spawn_stamp",
    "_stamp_staged_route_outcome",
    "_turn_ended_in_tool_error",
    "_verify_headless_scope",
    "build_stop_identity",
    "logger",
    "maybe_continue_headless_turn",
    "record_stop_early_return",
    "signal_stop",
]
