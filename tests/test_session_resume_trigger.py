"""Tests for cw.session_resume_trigger — the idle/paused resume trigger (#2212)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw import session_inbox
from cw.auto_dev_result import KNOWN_BLOCKER_REASONS, PAUSED_FOR_USER_INPUT_STATUSES
from cw.config import load_state, orchestrator_config_file, save_state
from cw.dev_queue import _derive_disposition
from cw.exceptions import CwError
from cw.models import (
    CwState,
    QueueItemStatus,
    SessionInboxMessage,
    SessionStatus,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.reconcile._shared import _STOPPED_WITHOUT_SENTINEL_REASON
from cw.session_resume_trigger import (
    _DELIVERED_REASON,
    _MESSAGE_RESOLVABLE_DISPOSITIONS,
    DEFERRED_LIVE_DELIVERY_REASON,
    FakeResumeTriggerAdapter,
    NativeDaemonResumeTriggerAdapter,
    ResumeTriggerAdapter,
    ResumeTriggerResult,
    get_resume_trigger_adapter,
)
from tests._clients_yaml import write_clients_yaml
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig, Session

_MESSAGE = SessionInboxMessage(
    id="msg00001",
    created_at=datetime(2026, 9, 22, 12, 0, 0, tzinfo=UTC),
    author="matt",
    body="Yes, go ahead and use the second approach.",
)


def _persist(session: Session) -> None:
    save_state(CwState(sessions=[session]))


def _eligible_session(sample_client: ClientConfig, **overrides: object) -> Session:
    kwargs: dict[str, object] = {
        "id": "sess2212",
        "name": "test-client/auto-dev/2212",
        "client": "test-client",
        "status": SessionStatus.IDLE,
        "workspace_path": sample_client.workspace_path,
        "worktree_path": sample_client.workspace_path,
        "surface_ref": "deadbeef",
        "claude_session_id": "aaaa1111-0000-0000-0000-000000000000",
        "started_at": datetime(2026, 9, 22, 11, 0, 0, tzinfo=UTC),
    }
    kwargs.update(overrides)
    return _make_daemon_session(**kwargs)


# ---------------------------------------------------------------------------
# FakeResumeTriggerAdapter
# ---------------------------------------------------------------------------


class TestFakeResumeTriggerAdapter:
    def test_satisfies_the_protocol(self) -> None:
        assert isinstance(FakeResumeTriggerAdapter(), ResumeTriggerAdapter)

    def test_records_calls(self, sample_client: ClientConfig) -> None:
        fake = FakeResumeTriggerAdapter()
        session = _eligible_session(sample_client)
        fake.trigger(session, _MESSAGE)
        assert fake.trigger_calls == [(session.id, _MESSAGE.id)]

    def test_default_result_is_delivered(self, sample_client: ClientConfig) -> None:
        result = FakeResumeTriggerAdapter().trigger(
            _eligible_session(sample_client), _MESSAGE
        )
        assert result.delivered is True

    def test_injected_result_is_returned(self, sample_client: ClientConfig) -> None:
        canned = ResumeTriggerResult(delivered=False, reason="nope")
        fake = FakeResumeTriggerAdapter(result=canned)
        assert fake.trigger(_eligible_session(sample_client), _MESSAGE) == canned


class TestFactory:
    def test_returns_the_native_daemon_adapter(self) -> None:
        assert isinstance(
            get_resume_trigger_adapter(), NativeDaemonResumeTriggerAdapter
        )

    def test_factory_result_satisfies_the_protocol(self) -> None:
        assert isinstance(get_resume_trigger_adapter(), ResumeTriggerAdapter)


# ---------------------------------------------------------------------------
# Gate: eligibility is checked before the daemon is touched at all
# ---------------------------------------------------------------------------


class TestGate:
    def test_running_task_and_active_session_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.ACTIVE)
        _persist(session)
        task = _make_ticket_task(
            ticket_id="2212",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=session.id,
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[task]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert result.reason == DEFERRED_LIVE_DELIVERY_REASON
        assert result.reason == (
            "session is live and mid-task; cw does not interrupt or respawn it"
        )
        # Regression guard: the deferred case must never reach the daemon.
        assert mock_native_daemon.spawn_calls == []
        assert mock_native_daemon.stop_calls == []

    def test_blocked_on_user_task_is_eligible_even_when_session_is_active(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """_route_stopped_without_sentinel never touches Session.status, so a
        parked row's session can still read ACTIVE — the two signals are OR'd.
        """
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.ACTIVE)
        _persist(session)
        task = _make_ticket_task(
            ticket_id="2212",
            client="test-client",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id=session.id,
            disposition="ambiguities_pending_resolution",
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[task]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is True
        assert len(mock_native_daemon.spawn_calls) == 1

    def test_idle_session_with_no_owning_task_is_eligible(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.IDLE)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is True
        assert len(mock_native_daemon.spawn_calls) == 1

    def test_another_sessions_blocked_task_does_not_grant_eligibility(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.ACTIVE)
        _persist(session)
        other = _make_ticket_task(
            ticket_id="9999",
            client="test-client",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id="othersid",
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[other]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert mock_native_daemon.spawn_calls == []


# ---------------------------------------------------------------------------
# Gate: park disposition (#2287) -- a message only resumes a park it can clear
# ---------------------------------------------------------------------------

# The ticket's four message-resolvable parks plus the abandoned-exit park
# (ADR-0017). Written out here, not imported from the module, so the test has
# a source of truth independent of the implementation's constant.
_RESOLVABLE_DISPOSITIONS = sorted(
    PAUSED_FOR_USER_INPUT_STATUSES | {"stopped_without_sentinel"}
)
# The mechanical parks the ticket names: a message cannot clear any of them.
_NAMED_MECHANICAL_DISPOSITIONS = [
    "dirty_worktree",
    "stale_dispatch_gate",
    "codex_review_orphaned_at_boot",
    "merge_gate_blocked",
    "attempt_cap_blocked",
    "terminal_sibling",
    "fix_dispatch_ref_unresolved",
]
_REFUSED_DISPOSITIONS = [
    *_NAMED_MECHANICAL_DISPOSITIONS,
    "finalize_gate_held",
    "awaiting_operator",
    "needs_salvage",
]


class TestParkDispositionGate:
    """``_gate_refusal`` resumes only a park an operator message can clear."""

    def _run(
        self,
        sample_client: ClientConfig,
        daemon: FakeNativeDaemonClient,
        *,
        session_status: SessionStatus,
        task_overrides: dict[str, object] | None = None,
    ) -> ResumeTriggerResult:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=session_status)
        _persist(session)
        overrides: dict[str, object] = {
            "ticket_id": "2287",
            "client": "test-client",
            "status": QueueItemStatus.BLOCKED_ON_USER,
            "session_id": session.id,
        }
        overrides.update(task_overrides or {})
        task = _make_ticket_task(**overrides)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=daemon)
        with patch("cw.session_resume_trigger.list_tickets", return_value=[task]):
            return adapter.trigger(session, _MESSAGE)

    def _assert_refused_untouched(
        self,
        daemon: FakeNativeDaemonClient,
        run: Callable[[], ResumeTriggerResult],
    ) -> ResumeTriggerResult:
        """Run *run*; assert a refusal that never touched the daemon (Invariant 4)."""
        with patch.object(
            daemon,
            "list_live_session_short_ids",
            wraps=daemon.list_live_session_short_ids,
        ) as live_ids:
            result = run()
        assert result.delivered is False
        assert daemon.spawn_calls == []
        assert daemon.stop_calls == []
        live_ids.assert_not_called()
        return result

    @pytest.mark.parametrize("disposition", _RESOLVABLE_DISPOSITIONS)
    def test_resolvable_disposition_resumes_an_active_session(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        disposition: str,
    ) -> None:
        result = self._run(
            sample_client,
            mock_native_daemon,
            session_status=SessionStatus.ACTIVE,
            task_overrides={"disposition": disposition},
        )
        assert result.delivered is True
        assert len(mock_native_daemon.spawn_calls) == 1

    @pytest.mark.parametrize(
        "session_status", [SessionStatus.ACTIVE, SessionStatus.IDLE]
    )
    def test_blocked_with_plan_ambiguous_resumes(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        session_status: SessionStatus,
    ) -> None:
        result = self._run(
            sample_client,
            mock_native_daemon,
            session_status=session_status,
            task_overrides={
                "disposition": "blocked",
                "blocked_reason": "plan_ambiguous",
            },
        )
        assert result.delivered is True
        assert len(mock_native_daemon.spawn_calls) == 1

    @pytest.mark.parametrize(
        "session_status", [SessionStatus.ACTIVE, SessionStatus.IDLE]
    )
    @pytest.mark.parametrize("disposition", _REFUSED_DISPOSITIONS)
    def test_mechanical_park_is_refused_with_its_disposition_named(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        disposition: str,
        session_status: SessionStatus,
    ) -> None:
        """The IDLE variant is the regression for the short-circuit that used
        to resume an IDLE session before looking at its row at all."""
        result = self._assert_refused_untouched(
            mock_native_daemon,
            lambda: self._run(
                sample_client,
                mock_native_daemon,
                session_status=session_status,
                task_overrides={"disposition": disposition},
            ),
        )
        assert f"disposition '{disposition}'" in result.reason
        assert "cannot clear" in result.reason
        assert "stays queued" in result.reason
        assert "cw dev-queue show 2287 -c test-client" in result.reason
        assert DEFERRED_LIVE_DELIVERY_REASON not in result.reason

    @pytest.mark.parametrize(
        ("blocked_reason", "wording"),
        [
            ("agent_block", "(blocker reason 'agent_block')"),
            (None, "(no blocker reason recorded)"),
        ],
    )
    def test_blocked_with_other_reason_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        blocked_reason: str | None,
        wording: str,
    ) -> None:
        result = self._assert_refused_untouched(
            mock_native_daemon,
            lambda: self._run(
                sample_client,
                mock_native_daemon,
                session_status=SessionStatus.ACTIVE,
                task_overrides={
                    "disposition": "blocked",
                    "blocked_reason": blocked_reason,
                },
            ),
        )
        assert f"disposition 'blocked' {wording}" in result.reason

    @pytest.mark.parametrize(
        "session_status", [SessionStatus.ACTIVE, SessionStatus.IDLE]
    )
    def test_no_recorded_disposition_is_refused_fail_closed(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        session_status: SessionStatus,
    ) -> None:
        result = self._assert_refused_untouched(
            mock_native_daemon,
            lambda: self._run(
                sample_client,
                mock_native_daemon,
                session_status=session_status,
                task_overrides={"disposition": None},
            ),
        )
        assert "no recorded disposition" in result.reason
        assert "cannot clear" in result.reason

    @pytest.mark.parametrize(
        "status", [QueueItemStatus.RUNNING, QueueItemStatus.COMPLETED, None]
    )
    def test_idle_session_without_a_blocked_row_is_still_eligible(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        status: QueueItemStatus | None,
    ) -> None:
        """No BLOCKED_ON_USER row owns the session: IDLE-only behaviour."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.IDLE)
        _persist(session)
        tasks = (
            []
            if status is None
            else [
                _make_ticket_task(
                    ticket_id="2287",
                    client="test-client",
                    status=status,
                    session_id=session.id,
                )
            ]
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=tasks):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is True
        assert len(mock_native_daemon.spawn_calls) == 1

    def test_active_session_with_a_running_row_keeps_the_deferred_reason(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        result = self._assert_refused_untouched(
            mock_native_daemon,
            lambda: self._run(
                sample_client,
                mock_native_daemon,
                session_status=SessionStatus.ACTIVE,
                task_overrides={"status": QueueItemStatus.RUNNING},
            ),
        )
        assert result.reason == DEFERRED_LIVE_DELIVERY_REASON

    def test_codex_orphan_link_is_matched_and_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """``session_id`` is cleared on the codex boot-orphan park; the row
        links back only through ``codex_orphan_session_id``."""
        result = self._assert_refused_untouched(
            mock_native_daemon,
            lambda: self._run(
                sample_client,
                mock_native_daemon,
                session_status=SessionStatus.ACTIVE,
                task_overrides={
                    "session_id": None,
                    "codex_orphan_session_id": "sess2212",
                    "disposition": "codex_review_orphaned_at_boot",
                },
            ),
        )
        assert "disposition 'codex_review_orphaned_at_boot'" in result.reason
        assert DEFERRED_LIVE_DELIVERY_REASON not in result.reason

    def test_park_changed_to_mechanical_between_outer_check_and_lock_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The locked recheck applies the same disposition gate: a row that
        moved from a resolvable park to a mechanical one is refused."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.ACTIVE)
        _persist(session)
        common: dict[str, object] = {
            "ticket_id": "2287",
            "client": "test-client",
            "status": QueueItemStatus.BLOCKED_ON_USER,
            "session_id": session.id,
        }
        resumable = _make_ticket_task(
            **common, disposition="ambiguities_pending_resolution"
        )
        mechanical = _make_ticket_task(**common, disposition="merge_gate_blocked")
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch(
            "cw.session_resume_trigger.list_tickets",
            side_effect=[[resumable], [mechanical]],
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert "disposition 'merge_gate_blocked'" in result.reason
        assert mock_native_daemon.spawn_calls == []
        assert mock_native_daemon.stop_calls == []


class TestParkGateDriftGuards:
    """Pin the gate's literals to the vocabularies they mirror (#2287)."""

    def test_plan_ambiguous_is_a_registered_blocker_reason(self) -> None:
        assert "plan_ambiguous" in KNOWN_BLOCKER_REASONS

    def test_a_blocked_sentinel_is_stamped_with_the_literal_the_gate_matches(
        self,
    ) -> None:
        assert _derive_disposition("blocked") == "blocked"

    def test_resolvable_set_matches_the_reconcile_constant(self) -> None:
        assert (
            PAUSED_FOR_USER_INPUT_STATUSES | {_STOPPED_WITHOUT_SENTINEL_REASON}
        ) == _MESSAGE_RESOLVABLE_DISPOSITIONS

    def test_no_named_mechanical_disposition_is_resolvable(self) -> None:
        assert (
            not set(_NAMED_MECHANICAL_DISPOSITIONS) & _MESSAGE_RESOLVABLE_DISPOSITIONS
        )


# ---------------------------------------------------------------------------
# NativeDaemonResumeTriggerAdapter: the respawn composition
# ---------------------------------------------------------------------------


class TestNativeDaemonResumeTriggerAdapter:
    def _trigger(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        daemon: FakeNativeDaemonClient,
        session: Session,
    ) -> ResumeTriggerResult:
        write_clients_yaml(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=daemon)
        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            return adapter.trigger(session, _MESSAGE)

    def test_spawns_with_resume_extra_args_and_never_stops(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        assert result.delivered is True
        extra_args = mock_native_daemon.spawn_extra_args[0]
        assert extra_args is not None
        assert extra_args[:2] == ["--resume", session.claude_session_id]
        # The gate makes a stop() unnecessary; resume_session's dead-surface
        # branch does not call it either.
        assert mock_native_daemon.stop_calls == []

    def test_resume_trigger_forwards_effort_for_opus_55_pin(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """Trigger respawn runs _resume_spawn_args, so it gets effort (#2350)."""
        from cw.worker_effort import WORKER_EFFORT_FLAG

        pinned = sample_client.model_copy(update={"worker_model": "claude-opus-5-5"})
        session = _eligible_session(pinned)
        result = self._trigger(tmp_config_dir, pinned, mock_native_daemon, session)

        assert result.delivered is True
        extra_args = mock_native_daemon.spawn_extra_args[0]
        assert extra_args is not None
        assert extra_args[-2:] == [WORKER_EFFORT_FLAG, "medium"]
        assert extra_args[extra_args.index("--model") + 1] == "claude-opus-5-5"

    def test_spawn_cwd_is_the_resolved_resume_cwd(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        self._trigger(tmp_config_dir, sample_client, mock_native_daemon, session)
        cwd, _prompt = mock_native_daemon.spawn_calls[0]
        assert cwd == session.worktree_path

    def test_prompt_carries_the_queued_message_body(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        self._trigger(tmp_config_dir, sample_client, mock_native_daemon, session)
        _cwd, prompt = mock_native_daemon.spawn_calls[0]
        assert _MESSAGE.body in prompt
        assert _MESSAGE.author in prompt

    def test_verifies_roster_registration_with_the_new_short_id(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        write_clients_yaml(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)
        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger._verify_roster_registration"
            ) as mock_verify,
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is True
        assert mock_verify.call_args.args[1] == result.surface_ref

    def test_updates_session_surface_ref_status_and_surface_bound_at(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        updated = load_state().sessions[0]
        assert updated.surface_ref == result.surface_ref
        assert updated.status == SessionStatus.ACTIVE
        assert updated.surface_bound_at is not None

    def test_emits_the_session_resumed_history_event(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client)
        write_clients_yaml(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)
        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch("cw.session_resume_trigger.record_event") as mock_record,
        ):
            adapter.trigger(session, _MESSAGE)

        assert mock_record.call_count == 1
        client_arg, event = mock_record.call_args.args
        assert client_arg == session.client
        assert event.event_type.value == "session_resumed"
        assert event.session_id == session.id

    def test_missing_claude_session_id_is_refused_without_spawning(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        session = _eligible_session(sample_client, claude_session_id=None)
        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        assert result.delivered is False
        assert "transcript" in result.reason
        assert mock_native_daemon.spawn_calls == []

    def test_spawn_failure_reports_not_delivered(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        mock_native_daemon.raise_usage_limit = True
        session = _eligible_session(sample_client)
        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        assert result.delivered is False
        assert result.reason
        assert load_state().sessions[0].surface_ref == "deadbeef"

    def test_does_not_resolve_the_daemon_client_at_construction(self) -> None:
        """Lazy: resolved inside _respawn, not __init__ (#2212 review finding 6)."""
        with patch(
            "cw.session_resume_trigger.get_native_daemon_client"
        ) as mock_factory:
            NativeDaemonResumeTriggerAdapter()
        assert mock_factory.call_count == 0

    def test_defaults_to_the_real_daemon_client_on_trigger(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter()
        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger.get_native_daemon_client",
                return_value=mock_native_daemon,
            ) as mock_factory,
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert mock_factory.call_count == 1
        assert result.delivered is True

    def test_corrupted_daemon_session_state_is_refused_not_raised(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """_resolve_resume_cwd raises CwError for a DAEMON session with no
        worktree_path (#940); the trigger reports it rather than exploding the
        operator's ``cw session send``.
        """
        session = _eligible_session(sample_client, worktree_path=None)
        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        assert result.delivered is False
        assert mock_native_daemon.spawn_calls == []


# ---------------------------------------------------------------------------
# The mailbox reader wiring (#2212 review finding 1): _respawn is the
# production consumer of read_unconsumed/acknowledge, and delivery is
# proven without ever hand-calling acknowledge -- that would just be
# re-simulating the consumer this section exists to exercise for real.
# ---------------------------------------------------------------------------


class TestMailboxReaderWiring:
    def test_a_queued_message_is_visible_to_the_session_after_respawn(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """End-to-end: append -> trigger -> the message is consumed.

        No hand-advance of the cursor anywhere in this test -- delivery is
        proven by ``_respawn`` alone.
        """
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        queued = session_inbox.append_message(
            session.id, author="matt", body="use the second approach"
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, queued)

        assert result.delivered is True
        assert session_inbox.read_unconsumed(session.id) == []
        _cwd, prompt = mock_native_daemon.spawn_calls[0]
        assert "use the second approach" in prompt

    def test_multiple_unconsumed_messages_are_all_delivered_in_one_respawn(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """A message queued before the session became eligible is not lost."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        session_inbox.append_message(session.id, author="matt", body="first answer")
        second = session_inbox.append_message(
            session.id, author="matt", body="second answer"
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, second)

        assert result.delivered is True
        _cwd, prompt = mock_native_daemon.spawn_calls[0]
        assert "first answer" in prompt
        assert "second answer" in prompt
        assert session_inbox.read_unconsumed(session.id) == []

    def test_falls_back_to_the_triggering_message_when_inbox_is_empty(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """A caller that never durably queued the message still gets a prompt."""
        session = _eligible_session(sample_client)
        self._trigger(tmp_config_dir, sample_client, mock_native_daemon, session)
        _cwd, prompt = mock_native_daemon.spawn_calls[0]
        assert _MESSAGE.body in prompt

    def test_fallback_message_not_in_inbox_leaves_cursor_and_reports_plain_delivery(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The fallback message was never queued, so there is nothing to ack."""
        session = _eligible_session(sample_client)
        consumed = session_inbox.append_message(session.id, author="m", body="old")
        session_inbox.acknowledge(session.id, consumed.id)

        result = self._trigger(
            tmp_config_dir, sample_client, mock_native_daemon, session
        )

        assert result.delivered is True
        assert result.reason == _DELIVERED_REASON
        assert session_inbox.load_cursor(session.id) == consumed.id

    def test_respawn_does_not_rewind_a_newer_ack(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """A message queued and acknowledged during the spawn stays consumed."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        queued = session_inbox.append_message(session.id, author="m", body="first")
        newer: list[str] = []

        def _ack_newer(*_args: object, **_kwargs: object) -> None:
            message = session_inbox.append_message(session.id, author="m", body="next")
            session_inbox.acknowledge(session.id, message.id)
            newer.append(message.id)

        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)
        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger._verify_roster_registration",
                side_effect=_ack_newer,
            ),
        ):
            result = adapter.trigger(session, queued)

        assert result.delivered is True
        assert [session_inbox.load_cursor(session.id)] == newer
        assert session_inbox.read_unconsumed(session.id) == []

    def _trigger(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        daemon: FakeNativeDaemonClient,
        session: Session,
    ) -> ResumeTriggerResult:
        write_clients_yaml(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=daemon)
        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            return adapter.trigger(session, _MESSAGE)


# ---------------------------------------------------------------------------
# Concurrent-send guard (#2212 review finding 3): a second trigger for a
# session already live in the daemon must decline, not double-spawn; a
# roster-registration failure after spawn_bg must stop the orphan.
# ---------------------------------------------------------------------------


class TestConcurrentSendGuard:
    def test_session_vanished_between_outer_check_and_the_lock_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The outer session object was resolved before the lock; if it is
        gone from state by the time _respawn reloads it fresh, decline
        rather than spawning against stale data."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        # Deliberately not persisted: `load_state()` inside `_respawn`
        # therefore finds no matching session.
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert mock_native_daemon.spawn_calls == []

    def test_transcript_lost_between_outer_check_and_the_lock_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(_eligible_session(sample_client, claude_session_id=None))
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert mock_native_daemon.spawn_calls == []

    def test_already_live_surface_declines_without_double_spawning(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """Simulates the race: a concurrent trigger already resumed this
        session (its new surface is live in the daemon) by the time this
        call reaches the per-session lock."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, surface_ref="alreadylive")
        _persist(session)
        mock_native_daemon._live.add("alreadylive")
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert result.surface_ref == "alreadylive"
        assert mock_native_daemon.spawn_calls == []

    def test_task_no_longer_blocked_between_outer_check_and_lock_is_refused(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The outer gate in trigger() and the recheck inside the lock must
        both see BLOCKED_ON_USER -- a task that moved on between them (e.g.
        an operator requeue racing a send) must not let a stale outer pass
        smuggle a respawn through (#2212 review round 2, finding 1/2)."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client, status=SessionStatus.ACTIVE)
        _persist(session)
        blocked_task = _make_ticket_task(
            ticket_id="2212",
            client="test-client",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id=session.id,
            disposition="ambiguities_pending_resolution",
        )
        running_task = _make_ticket_task(
            ticket_id="2212",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=session.id,
        )
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with patch(
            "cw.session_resume_trigger.list_tickets",
            side_effect=[[blocked_task], [running_task]],
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert result.reason == DEFERRED_LIVE_DELIVERY_REASON
        assert mock_native_daemon.spawn_calls == []

    def test_roster_registration_failure_stops_the_orphaned_process(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """spawn_bg succeeds but the worker never registers -- the orphan
        must be stopped, not left running with delivered=False and no
        indication anything was ever spawned (#2212 review finding 3)."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        mock_native_daemon.raise_unregistered = True
        adapter = NativeDaemonResumeTriggerAdapter(
            native_daemon=mock_native_daemon, roster_poll_timeout=0.0
        )

        with patch("cw.session_resume_trigger.list_tickets", return_value=[]):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert len(mock_native_daemon.spawn_calls) == 1
        spawned_short_id = f"{mock_native_daemon._counter:08x}"
        assert mock_native_daemon.stop_calls == [spawned_short_id]
        # State must not have been committed for a respawn that never
        # actually registered.
        assert load_state().sessions[0].surface_ref == "deadbeef"

    def test_roster_poll_oserror_stops_the_orphaned_process(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """An OSError from the roster poll (e.g. an unreadable roster file)
        gets the same orphan-stop compensation as a CwError (#2212 review
        round 6)."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(
            native_daemon=mock_native_daemon, roster_poll_timeout=0.0
        )

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger._verify_roster_registration",
                side_effect=OSError("roster unreadable"),
            ),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert len(mock_native_daemon.spawn_calls) == 1
        spawned_short_id = f"{mock_native_daemon._counter:08x}"
        assert mock_native_daemon.stop_calls == [spawned_short_id]
        assert load_state().sessions[0].surface_ref == "deadbeef"


# ---------------------------------------------------------------------------
# Scoped post-spawn compensation (#2212 review round 2, finding 3): a
# pre-commit failure (roster registration above, or mutate_state itself)
# stops the orphaned process; a post-commit failure (the history event or
# the mailbox cursor) must NOT stop a surface that is now the authoritative,
# genuinely-live state -- see docs/adr/0017-session-inbox-and-resume-trigger.md.
# ---------------------------------------------------------------------------


class TestPostSpawnCompensation:
    def test_mutate_state_failure_before_commit_stops_the_orphaned_process(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """mutate_state failing means nothing committed -- the same
        orphan-stop compensation as a roster-verify failure applies."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger.mutate_state",
                side_effect=OSError("disk full"),
            ),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert "disk full" in result.reason
        spawned_short_id = f"{mock_native_daemon._counter:08x}"
        assert mock_native_daemon.stop_calls == [spawned_short_id]
        # mutate_state was replaced entirely, so the real save never ran.
        assert load_state().sessions[0].surface_ref == "deadbeef"

    def test_post_commit_event_write_failure_does_not_stop_the_surface(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """Once mutate_state commits, the surface is genuinely live -- a
        failure recording SESSION_RESUMED or advancing the cursor must not
        stop it (that would manufacture a phantom): accept it, log it, and
        surface it in the reason, but still report delivered=True."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger.record_event",
                side_effect=OSError("history disk full"),
            ),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is True
        assert "post-commit" in result.reason
        assert mock_native_daemon.stop_calls == []
        updated = load_state().sessions[0]
        assert updated.status == SessionStatus.ACTIVE
        assert updated.surface_ref == result.surface_ref

    @pytest.mark.parametrize(
        "failure",
        [OSError("quoted body"), CwError("quoted body"), ValueError("quoted body")],
        ids=lambda exc: type(exc).__name__,
    )
    def test_post_commit_ack_failure_still_reports_delivered(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        caplog: pytest.LogCaptureFixture,
        failure: Exception,
    ) -> None:
        """Same as the history-event case, but the failure is the mailbox
        acknowledgement. Its text may quote a message body (a pydantic error
        does), so neither the log nor the reason may carry it."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        queued = session_inbox.append_message(session.id, author="matt", body="go")
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch("cw.session_resume_trigger.acknowledge", side_effect=failure),
        ):
            result = adapter.trigger(session, queued)

        assert result.delivered is True
        assert "post-commit" in result.reason
        assert type(failure).__name__ in result.reason
        assert mock_native_daemon.stop_calls == []
        assert load_state().sessions[0].status == SessionStatus.ACTIVE
        (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert record.exc_info is None
        for text in (session.id, queued.id, type(failure).__name__):
            assert text in record.getMessage()
        assert "quoted body" not in record.getMessage()
        assert "quoted body" not in result.reason


# ---------------------------------------------------------------------------
# Commit precondition (#2212 review round 4, finding 1): a no-op _update --
# the session vanished, went terminal, or moved since `fresh` was read,
# all during the spawn/roster-verify window, which _resume_trigger_lock does
# not guard against a caller mutating state through a different path -- must
# not be treated as a successful commit. It belongs on the pre-commit side
# of the boundary: stop the surface, do not advance the cursor.
# ---------------------------------------------------------------------------


class TestCommitPrecondition:
    def test_session_vanishing_during_spawn_window_is_a_failed_commit(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The session disappears from state between the roster-verify poll
        and the commit -- _update's precondition must catch the no-op write
        instead of mutate_state returning normally being read as success."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        def _vanish(*_args: object, **_kwargs: object) -> None:
            save_state(CwState(sessions=[]))

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger._verify_roster_registration",
                side_effect=_vanish,
            ),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert "state changed during respawn" in result.reason
        spawned_short_id = f"{mock_native_daemon._counter:08x}"
        assert mock_native_daemon.stop_calls == [spawned_short_id]

    def test_session_going_terminal_during_spawn_window_is_not_resurrected(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """The session independently completes during the spawn/roster-verify
        window -- the commit must not set it back to ACTIVE."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        adapter = NativeDaemonResumeTriggerAdapter(native_daemon=mock_native_daemon)

        def _complete(*_args: object, **_kwargs: object) -> None:
            completed = _eligible_session(sample_client, status=SessionStatus.COMPLETED)
            save_state(CwState(sessions=[completed]))

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch(
                "cw.session_resume_trigger._verify_roster_registration",
                side_effect=_complete,
            ),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        updated = load_state().sessions[0]
        assert updated.status == SessionStatus.COMPLETED
        assert updated.surface_ref == "deadbeef"
        spawned_short_id = f"{mock_native_daemon._counter:08x}"
        assert mock_native_daemon.stop_calls == [spawned_short_id]

    def test_stop_failure_during_precommit_compensation_is_logged(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        mock_native_daemon: FakeNativeDaemonClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed daemon.stop() during pre-commit compensation must not
        vanish silently -- it leaks an untracked process with nothing
        recording it (#2212 review round 4, finding 2)."""
        write_clients_yaml(sample_client)
        session = _eligible_session(sample_client)
        _persist(session)
        mock_native_daemon.raise_unregistered = True
        adapter = NativeDaemonResumeTriggerAdapter(
            native_daemon=mock_native_daemon, roster_poll_timeout=0.0
        )

        with (
            patch("cw.session_resume_trigger.list_tickets", return_value=[]),
            patch.object(
                mock_native_daemon, "stop", side_effect=RuntimeError("stop failed")
            ),
            caplog.at_level(logging.ERROR, logger="cw.session_resume_trigger"),
        ):
            result = adapter.trigger(session, _MESSAGE)

        assert result.delivered is False
        assert any("failed to stop orphaned" in r.message for r in caplog.records)


class TestResumeTriggerResult:
    def test_is_frozen(self) -> None:
        result = ResumeTriggerResult(delivered=True, reason="ok")
        field = "delivered"  # indirection keeps mypy off a read-only assignment
        with pytest.raises(AttributeError):
            setattr(result, field, False)

    def test_surface_ref_defaults_to_none(self) -> None:
        assert ResumeTriggerResult(delivered=False, reason="r").surface_ref is None


class TestMovedResumeHelpers:
    """Resume helpers for managed workers."""

    def test_worker_uses_stamped_worktree(
        self,
        sample_client: ClientConfig,
        tmp_path: Path,
    ) -> None:
        from cw import session_resume_trigger as trigger
        from cw.models import Session, SessionPurpose, SessionStatus

        worktree = tmp_path / "wt"
        session = Session(
            id="user-impl",
            name="test-client/impl",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.IDLE,
            workspace_path=sample_client.workspace_path,
            worktree_path=worktree,
        )

        assert trigger._resolve_resume_cwd(session, sample_client) == worktree

    @pytest.mark.parametrize("purpose", ["fix", "review", "plan", "finalize"])
    def test_worker_uses_explicit_cwd(
        self, sample_client: ClientConfig, purpose: str
    ) -> None:
        """Purposes outside WORKTREE_PURPOSES may respawn on the main checkout.

        The guard is deliberately real: it would raise for this path (#3253).
        """
        from cw import session_resume_trigger as trigger
        from cw.models import Session, SessionPurpose, SessionStatus

        session = Session(
            id=f"user-{purpose}",
            name=f"test-client/{purpose}",
            client="test-client",
            purpose=SessionPurpose(purpose),
            status=SessionStatus.IDLE,
            workspace_path=sample_client.workspace_path,
            worktree_path=sample_client.workspace_path,
        )

        cwd = trigger._resolve_resume_cwd(session, sample_client)

        assert cwd == sample_client.workspace_path

    def test_worker_resume_adds_no_deny_of_cws_own(
        self, sample_client: ClientConfig
    ) -> None:
        from cw import session_resume_trigger as trigger
        from cw.models import Session, SessionPurpose, SessionStatus

        session = Session(
            id="user-impl",
            name="test-client/impl",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.IDLE,
            workspace_path=sample_client.workspace_path,
            claude_session_id="transcript-1",
        )

        args, _ = trigger._resume_spawn_args(session, sample_client)
        assert args == ["--resume", "transcript-1"]

    @pytest.mark.parametrize("orchestrator", [False, True])
    def test_respawn_forwards_the_operator_patterns_exactly(
        self, tmp_config_dir: Path, sample_client: ClientConfig, orchestrator: bool
    ) -> None:
        from cw import session_resume_trigger as trigger

        config = orchestrator_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("disallowed_mcp_tools: [a, b]\n", encoding="utf-8")
        session = _eligible_session(sample_client, is_orchestrator=orchestrator)

        extra_args, _permission_mode = trigger._resume_spawn_args(
            session, sample_client
        )

        assert extra_args == [
            "--resume",
            session.claude_session_id,
            "--disallowed-tools=a,b",
        ]
