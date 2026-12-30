"""Tests for the narrow stop-key writer (``src/cw/guided_automation.py``, #4424).

Every test edits a sandbox ``clients.yaml``. The commands around it are covered in
``tests/test_cli_guided_offer.py``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cw import guided_automation as automation
from cw.config import (
    clients_file,
    dev_queue_file,
    load_clients,
    load_state,
    orchestrator_config_file,
    save_state,
)
from cw.dev_queue import save_dev_queue
from cw.exceptions import CwError
from cw.models import DevQueueStore, QueueItemStatus, SessionStatus
from cw.setup_record import automation_record_path
from tests._clients_yaml import ClientSpec, pipeline_stages_extra, write_clients_yaml
from tests._shared.default_paths import default_path
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CLIENT = "acme"
ALL = automation.STAGES
PLAN_AND_REVIEW = ("plan", "review")
STOP_KEYS = {"impl_gate", "review_gate", "finalize_gate"}


def _write(text: str) -> None:
    path = clients_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _client(lanes: list[Mapping[str, object]] | None = None, **extra: object) -> None:
    write_clients_yaml(
        ClientSpec(CLIENT, default_path("ws"), lanes=lanes or (), extra=extra)
    )


def _write_global(text: str) -> None:
    path = orchestrator_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _entry(name: str = CLIENT) -> dict[str, Any]:
    entry: dict[str, Any] = yaml.safe_load(clients_file().read_text())["clients"][name]
    return entry


def _apply(*selected: str) -> automation.Applied:
    digest = automation.propose(CLIENT, selected).digest
    return automation.apply(CLIENT, selected, digest)


def _changes(changes: list[automation.Change]) -> list[tuple[object, ...]]:
    return [(c.lane, c.key, c.before, c.after) for c in changes]


class TestPropose:
    @pytest.mark.parametrize(
        ("selected", "written"),
        [
            (("plan",), {"impl_gate", "review_gate", "finalize_gate"}),
            (("implement",), {"review_gate", "finalize_gate"}),
            (("review",), {"impl_gate", "finalize_gate"}),
            (("finalize",), {"impl_gate", "review_gate"}),
            (PLAN_AND_REVIEW, {"impl_gate", "finalize_gate"}),
            (("implement", "review"), {"finalize_gate"}),
            (("implement", "review", "finalize"), set()),
            (ALL, set()),
        ],
    )
    def test_a_fresh_client_gets_a_stop_for_each_stage_left_out(
        self, selected: tuple[str, ...], written: set[str]
    ) -> None:
        _client()
        before = _entry()

        _apply(*selected)

        assert _entry() == {**before, **dict.fromkeys(written, "manual")}

    def test_nothing_to_change_keeps_the_bytes(self) -> None:
        # Not in ruamel's default style, so any rewrite would show.
        _write(f'clients:\n    {CLIENT}:\n        workspace_path:   "/ws"\n')
        before = clients_file().read_bytes()

        proposal = automation.propose(CLIENT, ALL)

        assert proposal.new == proposal.old == before
        assert proposal.changes == []
        assert proposal.diff == ""

    def test_the_diff_shows_the_file_lines(self) -> None:
        _client()
        proposal = automation.propose(CLIENT, PLAN_AND_REVIEW)
        assert proposal.diff.startswith(f"--- {clients_file()}\n+++ {clients_file()}\n")
        assert "\n+    impl_gate: manual\n" in proposal.diff
        assert "\n-" not in proposal.diff.partition("\n")[2].partition("\n")[2]

    def test_the_digest_covers_the_old_and_the_new_bytes(self) -> None:
        _client()
        first = automation.propose(CLIENT, PLAN_AND_REVIEW).digest
        assert first != automation.propose(CLIENT, ("plan",)).digest
        clients_file().write_text(clients_file().read_text() + "# note\n")
        assert first != automation.propose(CLIENT, PLAN_AND_REVIEW).digest

    def test_an_explicit_null_is_replaced_in_place(self) -> None:
        _write(
            f"clients:\n  {CLIENT}:\n    impl_gate: null\n    workspace_path: /ws\n"
            "    review_gate: manual\n    finalize_gate: manual\n"
        )
        _apply("plan")
        assert clients_file().read_text().count("impl_gate") == 1
        assert _entry()["impl_gate"] == "manual"

    def test_a_global_finalize_stop_needs_no_client_key(self) -> None:
        _client()
        _write_global("default_finalize_gate: manual\n")

        proposal = automation.propose(CLIENT, ("implement", "review"))

        assert proposal.changes == []
        assert proposal.notes[-1] == (
            "default_finalize_gate in orchestrator.yaml already stops before finalize,"
            " so no client key is written."
        )

    def test_the_global_note_needs_the_global_to_be_the_source(self) -> None:
        _client(finalize_gate="manual")
        _write_global("default_finalize_gate: manual\n")
        for selected in (("implement", "review"), ALL):
            notes = automation.propose(CLIENT, selected).notes
            assert not [n for n in notes if n.startswith("default_finalize_gate")]

    def test_notes(self) -> None:
        _client()
        always = [
            "A failed or cancelled ticket picks up these settings if it is requeued"
            " later.",
            "Ticket-level settings (--hold-finalize, --signoff, scope_hint: large) are"
            " not shown and still stop a ticket.",
        ]
        monolith = (
            "cw spawn refuses the /auto-dev monolith for a client with impl_gate or"
            " review_gate."
        )
        assert automation.propose(CLIENT, ALL).notes == always
        for selected in (("implement", "finalize"), ("review", "finalize")):
            assert automation.propose(CLIENT, selected).notes == [*always, monolith]
        assert automation.propose(CLIENT, ("implement", "review")).notes == always

    def test_a_lane_stop_left_in_place_also_gets_the_monolith_note(self) -> None:
        _client([{"name": "a", "impl_gate": "manual"}], impl_gate="manual")
        notes = automation.propose(CLIENT, ("review", "finalize")).notes
        assert any("monolith" in note for note in notes)

    def test_an_unknown_client_is_refused(self) -> None:
        _client()
        with pytest.raises(CwError, match="ghost"):
            automation.propose("ghost", ALL)


class TestLanes:
    def test_only_the_selected_stages_lose_their_lane_stops(self) -> None:
        gates = dict.fromkeys(sorted(STOP_KEYS), "manual")
        _client([{"name": "a", **gates}, {"name": "b", "review_gate": "manual"}])

        applied = _apply("implement", "review")

        assert _entry()["lanes"] == [
            {"name": "a", "finalize_gate": "manual"},
            {"name": "b"},
        ]
        assert _entry()["finalize_gate"] == "manual"
        assert _changes(applied.proposal.changes) == [
            ("a", "impl_gate", "manual", None),
            ("a", "review_gate", "manual", None),
            ("b", "review_gate", "manual", None),
            (None, "finalize_gate", None, "manual"),
        ]

    def test_no_lane_is_created(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        assert "lanes" not in _entry()

    def test_a_stop_on_the_first_line_of_a_lane_is_removed(self) -> None:
        _write(
            f"clients:\n  {CLIENT}:\n    workspace_path: /ws\n    lanes:\n"
            "    - impl_gate: manual\n      name: a\n"
        )
        _apply(*ALL)
        assert _entry()["lanes"] == [{"name": "a"}]

    @pytest.mark.parametrize(
        "stops",
        [("impl_gate",), ("impl_gate", "review_gate")],
        ids=["one", "two"],
    )
    def test_a_comment_below_a_lanes_first_stops_survives(
        self, stops: tuple[str, ...]
    ) -> None:
        head = f"clients:\n  {CLIENT}:\n    workspace_path: /ws\n    lanes:\n"
        tail = "    finalize_gate: manual\n"
        first, *rest = (f"{key}: manual\n" for key in stops)
        _write(
            f"{head}    - {first}"
            + "".join(f"      {line}" for line in rest)
            + f"      # about this lane\n      name: a\n{tail}"
        )

        _apply("implement", "review")

        assert clients_file().read_text() == (
            f"{head}      # about this lane\n    - name: a\n{tail}"
        )

        automation.undo(CLIENT)

        assert "      # about this lane\n" in clients_file().read_text()
        assert _entry()["lanes"] == [{"name": "a", **dict.fromkeys(stops, "manual")}]


class TestStillStops:
    def test_signoff_and_the_global_defaults_are_listed(self) -> None:
        _client([{"name": "a", "signoff": "operator"}, {"name": "b"}])
        _write_global("default_finalize_gate: manual\n")

        found = automation.propose(CLIENT, ALL).still_stops

        finalize = {"boundary": "finalize", "key": "finalize_gate", "source": "global"}
        assert found == [
            {"lane": "a", **finalize},
            {"lane": "a", "boundary": "finalize", "key": "signoff", "source": "lane"},
            {"lane": "b", **finalize},
        ]

    def test_the_global_signoff_is_listed(self) -> None:
        _client()
        _write_global("default_signoff: operator\n")
        (stop,) = automation.propose(CLIENT, ("finalize",)).still_stops
        assert (stop["lane"], stop["key"], stop["source"]) == (
            "default",
            "signoff",
            "global",
        )

    def test_only_selected_boundaries_that_apply_are_listed(self) -> None:
        _client()
        _write_global("default_signoff: operator\n")
        assert automation.propose(CLIENT, ("implement", "review")).still_stops == []
        _client(lanes=None, **pipeline_stages_extra("plan", "impl", "finalize"))
        assert automation.propose(CLIENT, ALL).still_stops == []


class TestOtherContent:
    _TEXT = f"""\
# top
clients:
  # about acme
  {CLIENT}:  # eol
    # first
    workspace_path: /x
    impl_gate: manual  # mine
    # about lanes
    lanes:
    - name: a
      finalize_gate: manual
    # about b
    - name: b
    review_gate: manual

  # about beta
  beta:
    workspace_path: /y
    review_gate: manual
"""

    def test_comments_and_other_clients_survive(self) -> None:
        _write(self._TEXT)
        beta = _entry("beta")

        _apply(*ALL)

        dropped = (
            "    impl_gate:",
            "      finalize_gate:",
            "    review_gate: manual\n\n",
        )
        kept = self._TEXT
        for line in dropped:
            start = kept.index(line)
            kept = kept[:start] + kept[kept.index("\n", start) + 1 :]
        assert clients_file().read_text() == kept
        assert _entry("beta") == beta

    def test_a_comment_below_a_clients_first_key_survives(self) -> None:
        _write(
            f"clients:\n  {CLIENT}:\n    impl_gate: manual\n"
            "    # about the workspace\n    workspace_path: /x  # inline\n"
            "    review_gate: manual\n    finalize_gate: manual\n"
        )

        _apply("implement")

        assert clients_file().read_text() == (
            f"clients:\n  {CLIENT}:\n"
            "    # about the workspace\n    workspace_path: /x  # inline\n"
            "    review_gate: manual\n    finalize_gate: manual\n"
        )
        assert _entry() == {
            "workspace_path": "/x",
            "review_gate": "manual",
            "finalize_gate": "manual",
        }

    def test_an_added_key_stays_above_the_next_clients_comment(self) -> None:
        _write(
            f"clients:\n  {CLIENT}:\n    workspace_path: /x\n\n  # about beta\n"
            "  beta:\n    workspace_path: /y\n"
        )
        before = clients_file().read_bytes()

        _apply("implement", "review")

        text = clients_file().read_text()
        assert text.index("finalize_gate") < text.index("# about beta")
        automation.undo(CLIENT)
        assert clients_file().read_bytes() == before

    @pytest.mark.parametrize(
        "text",
        [
            f"clients:\n  {CLIENT}: &a\n    workspace_path: /x\n  beta: *a\n",
            f"base: &b\n  impl_gate: manual\nclients:\n  {CLIENT}:\n    <<: *b\n"
            "    workspace_path: /x\n",
            f"clients:\n  {CLIENT}:\n    workspace_path: /x\n    workspace_path: /y\n",
            f"clients:\n  {CLIENT}: {{impl_gate: manual,\n    # why\n"
            "    workspace_path: /x}\n",
        ],
        ids=["aliased-client", "merge-key", "duplicate-key", "commented-flow"],
    )
    def test_an_edit_that_would_change_more_is_refused(self, text: str) -> None:
        _write(text)
        # The first shares the entry, so an added stop would reach beta too.
        selected = PLAN_AND_REVIEW if "beta" in text else ("implement", "finalize")

        with pytest.raises(CwError, match="edit it by hand") as caught:
            automation.propose(CLIENT, selected)

        assert "Nothing was changed." in str(caught.value)
        assert clients_file().read_text() == text

    def test_a_flow_style_entry_is_edited(self) -> None:
        _write(
            f"clients:\n  {CLIENT}: {{workspace_path: /x, impl_gate: manual}}\n",
        )
        _apply(*ALL)
        assert _entry() == {"workspace_path": "/x"}

    def test_an_absent_orchestrator_file_stays_absent(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        automation.undo(CLIENT)
        assert not orchestrator_config_file().exists()


@pytest.mark.parametrize("content", [None, b"\xff\xfe"], ids=["absent", "not-text"])
def test_an_unreadable_file_is_named(content: bytes | None) -> None:
    _client()
    if content is None:
        clients_file().unlink()
    else:
        clients_file().write_bytes(content)
    with pytest.raises(CwError, match=f"could not read {clients_file()}: "):
        automation.propose(CLIENT, ALL)


class TestUnenforceable:
    @pytest.mark.parametrize(
        ("stages", "selected", "key", "reason"),
        [
            (
                ("plan", "impl", "finalize"),
                ("implement", "finalize"),
                "review_gate",
                "absent",
            ),
            (
                ("impl", "review", "finalize"),
                ("review", "finalize"),
                "impl_gate",
                "first",
            ),
            (
                ("plan", "impl", "finalize"),
                ("implement", "review"),
                "finalize_gate",
                "no_review_stage",
            ),
        ],
    )
    def test_a_stop_that_cannot_apply_on_one_lane_is_not_saved(
        self, stages: tuple[str, ...], selected: tuple[str, ...], key: str, reason: str
    ) -> None:
        _client([{"name": "a"}, {"name": "b", **pipeline_stages_extra(*stages)}])
        before = clients_file().read_bytes()

        proposal = automation.propose(CLIENT, selected)

        assert proposal.unenforceable == [{"lane": "b", "key": key, "reason": reason}]
        with pytest.raises(CwError) as caught:
            automation.apply(CLIENT, selected, proposal.digest)
        assert str(caught.value) == (
            f"cannot write {key} for lane 'b': {reason}. Nothing was changed."
        )
        assert clients_file().read_bytes() == before
        assert not automation_record_path(CLIENT).exists()

    def test_a_broken_stop_this_choice_does_not_write_is_not_reported(self) -> None:
        stages = pipeline_stages_extra("impl", "review", "finalize")
        _client(lanes=None, impl_gate="manual", **stages)
        assert automation.propose(CLIENT, ("review",)).unenforceable == []


def _busy_row(**fields: object) -> None:
    task = _make_ticket_task(ticket_id="9", client=CLIENT, lane="default", **fields)
    save_dev_queue(DevQueueStore(tasks=[task]))


def _live_session(status: SessionStatus = SessionStatus.ACTIVE) -> None:
    state = load_state()
    state.sessions = [_make_daemon_session(name="s1", client=CLIENT, status=status)]
    save_state(state)


class TestInFlight:
    _LEAD = f"client '{CLIENT}' has work in flight, so nothing was changed. "

    def test_apply_names_the_work_and_the_edit_by_hand(self) -> None:
        _client([{"name": "a", "review_gate": "manual"}])
        digest = automation.propose(CLIENT, ("review",)).digest
        _busy_row(status=QueueItemStatus.PENDING)
        _live_session()
        before = (clients_file().read_bytes(), dev_queue_file().read_bytes())

        with pytest.raises(CwError) as caught:
            automation.apply(CLIENT, ("review",), digest)

        assert str(caught.value) == (
            f"{self._LEAD}Dev-queue rows: 9 (pending). Sessions: s1 (active). Finish"
            " or cancel them and run again, or restore the stops by hand: in"
            f" {clients_file()}, set impl_gate: manual under clients.{CLIENT}, set"
            f" finalize_gate: manual under clients.{CLIENT}."
        )
        assert (clients_file().read_bytes(), dev_queue_file().read_bytes()) == before
        assert not automation_record_path(CLIENT).exists()

    def test_apply_that_only_removes_stops_has_none_to_restore(self) -> None:
        _client(impl_gate="manual")
        _live_session()
        with pytest.raises(CwError) as caught:
            automation.apply(CLIENT, ALL, None)
        assert str(caught.value) == (
            f"{self._LEAD}Sessions: s1 (active). Finish or cancel them and run again."
            " This change adds no stop, so there is none to restore by hand."
        )

    def test_undo_names_the_lane_stop_to_restore(self) -> None:
        _client([{"name": "a", "review_gate": "manual"}])
        _apply(*ALL)
        _busy_row(status=QueueItemStatus.RUNNING)
        before = clients_file().read_bytes()

        with pytest.raises(CwError) as caught:
            automation.undo(CLIENT)

        assert str(caught.value) == (
            f"{self._LEAD}Dev-queue rows: 9 (running). Finish or cancel them and run"
            f" again, or restore the stops by hand: in {clients_file()}, set"
            f" review_gate: manual on lane 'a' of clients.{CLIENT}."
        )
        assert clients_file().read_bytes() == before
        assert automation_record_path(CLIENT).exists()

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.COMPLETED,
            QueueItemStatus.FAILED,
            QueueItemStatus.CANCELLED,
        ],
    )
    def test_finished_work_does_not_block(self, status: QueueItemStatus) -> None:
        _client()
        _busy_row(status=status)
        _live_session(SessionStatus.COMPLETED)
        _apply(*PLAN_AND_REVIEW)
        automation.undo(CLIENT)


class TestApply:
    def test_a_repeated_apply_is_unchanged_before_the_digest_is_compared(self) -> None:
        _client()
        digest = automation.propose(CLIENT, PLAN_AND_REVIEW).digest
        automation.apply(CLIENT, PLAN_AND_REVIEW, digest)
        after = clients_file().read_bytes()
        record = automation_record_path(CLIENT).read_bytes()

        again = automation.apply(CLIENT, PLAN_AND_REVIEW, digest)

        assert again.proposal.changes == []
        assert again.record_path == automation_record_path(CLIENT)
        assert clients_file().read_bytes() == after
        assert automation_record_path(CLIENT).read_bytes() == record

    @pytest.mark.parametrize("expect", [None, "0" * 64])
    def test_another_digest_is_refused(self, expect: str | None) -> None:
        _client()
        before = clients_file().read_bytes()
        with pytest.raises(CwError) as caught:
            automation.apply(CLIENT, PLAN_AND_REVIEW, expect)
        assert str(caught.value) == (
            "clients.yaml or the selection differs from the preview; run cw guided"
            " preview again. Nothing was changed."
        )
        assert clients_file().read_bytes() == before
        assert not automation_record_path(CLIENT).exists()

    def test_the_record_is_private(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        path = automation_record_path(CLIENT)
        assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_text()) == {
            "schema_version": 1,
            "changes": [
                {"lane": None, "key": key, "before": None, "after": "manual"}
                for key in ("impl_gate", "finalize_gate")
            ],
        }

    @pytest.mark.parametrize(
        "record",
        [
            b"not json",
            b"\xff",
            b'{"schema_version": 2, "changes": []}',
            b'{"changes": []}',
        ],
    )
    def test_an_unreadable_record_stops_apply_and_undo(self, record: bytes) -> None:
        _client()
        path = automation_record_path(CLIENT)
        path.parent.mkdir(parents=True)
        path.write_bytes(record)
        before = clients_file().read_bytes()

        with pytest.raises(CwError, match="not a readable automation record"):
            _apply(*PLAN_AND_REVIEW)
        with pytest.raises(CwError, match="not a readable automation record"):
            automation.undo(CLIENT)

        assert path.read_bytes() == record
        assert clients_file().read_bytes() == before

    @pytest.mark.parametrize("earlier", [True, False])
    def test_a_failed_file_write_leaves_the_record_as_it_was(
        self, monkeypatch: pytest.MonkeyPatch, earlier: bool
    ) -> None:
        _client()
        if earlier:
            _apply("plan")
        path = automation_record_path(CLIENT)
        saved = path.read_bytes() if earlier else None
        before = clients_file().read_bytes()

        def _full(_path: Path, _text: str) -> None:
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as patch:
            patch.setattr(automation, "atomic_write_text", _full)
            with pytest.raises(CwError, match="No space left on device"):
                _apply(*PLAN_AND_REVIEW)

        assert clients_file().read_bytes() == before
        assert (path.read_bytes() if path.exists() else None) == saved
        if earlier:
            assert len(automation.undo(CLIENT).changes) == 3
            assert not STOP_KEYS & set(_entry())

    def test_a_failed_record_write_saves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _client()
        before = clients_file().read_bytes()

        def _full(*_args: object, **_kwargs: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(automation, "atomic_write_bytes", _full)
        with pytest.raises(CwError, match="automation-records"):
            _apply(*PLAN_AND_REVIEW)
        assert clients_file().read_bytes() == before


class TestUndo:
    def test_two_applies_then_undo_return_to_the_original(self) -> None:
        _client([{"name": "a", "impl_gate": "manual"}], review_gate="manual")
        before = _entry()
        _apply(*ALL)
        _apply("plan")

        undone = automation.undo(CLIENT)

        assert _entry() == before
        assert undone.kept == []
        assert not automation_record_path(CLIENT).exists()

    def test_applies_that_cancel_out_leave_no_record(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        applied = _apply(*ALL)
        assert applied.record_path is None
        assert not automation_record_path(CLIENT).exists()

    def test_a_key_edited_since_is_kept(self) -> None:
        _client()
        _apply("plan")
        text = clients_file().read_text().replace("    impl_gate: manual\n", "")
        clients_file().write_text(text)

        undone = automation.undo(CLIENT)

        assert not STOP_KEYS & set(_entry())
        assert undone.kept == [
            {"lane": None, "key": "impl_gate", "current": None, "expected": "manual"}
        ]
        assert _changes(undone.changes) == [
            (None, "review_gate", "manual", None),
            (None, "finalize_gate", "manual", None),
        ]

    def test_nothing_restored_leaves_the_file_unwritten(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _client()
        written = clients_file().read_text()
        _apply(*ALL[:1])
        clients_file().write_text(written)  # every stop taken out by hand
        saved: list[Path] = []
        monkeypatch.setattr(
            automation, "atomic_write_text", lambda path, _text: saved.append(path)
        )
        undone = automation.undo(CLIENT)
        assert (undone.changes, len(undone.kept), saved) == ([], 3, [])

    def test_every_write_passes_the_real_state_guard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _client()
        guarded: list[Path] = []
        monkeypatch.setattr(automation, "refuse_real_state_write", guarded.append)
        _apply(*PLAN_AND_REVIEW)
        assert guarded == [automation_record_path(CLIENT), clients_file()]

    def test_a_removed_lane_is_kept_out(self) -> None:
        _client([{"name": "a", "impl_gate": "manual"}, {"name": "b"}])
        _apply(*ALL)
        _client([{"name": "b"}])

        undone = automation.undo(CLIENT)

        assert undone.changes == []
        assert undone.kept == [
            {"lane": "a", "key": "impl_gate", "current": None, "expected": None}
        ]
        assert _entry()["lanes"] == [{"name": "b"}]

    def test_apply_hand_edit_apply_undo_keeps_hand_edit(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        # By hand: no stop before implementation any more.
        text = clients_file().read_text().replace("    impl_gate: manual\n", "")
        clients_file().write_text(text)
        _apply("review")  # writes impl_gate again

        automation.undo(CLIENT)

        assert not STOP_KEYS & set(_entry())

    def test_hand_added_stop_survives_a_second_apply_and_undo(self) -> None:
        _client(impl_gate="manual")
        _apply(*ALL)
        clients_file().write_text(
            clients_file().read_text()
            + "    impl_gate: manual\n    review_gate: manual\n"
        )
        _apply("implement", "review", "finalize")

        automation.undo(CLIENT)

        assert _entry()["impl_gate"] == _entry()["review_gate"] == "manual"

    def test_dry_run_reports_the_work_in_flight_and_writes_nothing(self) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)
        _busy_row(status=QueueItemStatus.PENDING)
        before = clients_file().read_bytes()

        shown = automation.undo(CLIENT, dry_run=True)

        assert shown.blocking == {
            "rows": [{"ticket_id": "9", "status": "pending", "lane": "default"}],
            "sessions": [],
        }
        assert len(shown.changes) == 2
        assert "-    impl_gate: manual" in shown.diff
        assert clients_file().read_bytes() == before
        assert automation_record_path(CLIENT).exists()

    def test_nothing_recorded(self) -> None:
        _client()
        undone = automation.undo(CLIENT)
        assert (undone.changes, undone.kept, undone.diff) == ([], [], "")

    def test_a_failed_file_write_keeps_the_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _client()
        _apply(*PLAN_AND_REVIEW)

        def _full(_path: Path, _text: str) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(automation, "atomic_write_text", _full)
        with pytest.raises(CwError, match="No space left on device"):
            automation.undo(CLIENT)
        assert automation_record_path(CLIENT).exists()


@pytest.mark.parametrize(
    "selected",
    [ALL, ("plan",), ("implement",), ("review",), ("finalize",), PLAN_AND_REVIEW],
)
def test_automate_never_touches_merge_settings(
    selected: tuple[str, ...], tmp_path: Path
) -> None:
    """ADR-0026 invariant 4: a relaxed stop changes no merge setting."""
    project = tmp_path / "repo" / ".claude" / "project-config.yaml"
    project.parent.mkdir(parents=True)
    project.write_text("pr:\n  auto_merge: false\n")
    # prep_pr_finalize's layout: one empty file per quoted branch name.
    marker = tmp_path / "repo" / ".git" / "cw-no-arm" / "dev%2F123"
    marker.parent.mkdir(parents=True)
    marker.touch()
    _write_global("default_signoff: operator\n")
    write_clients_yaml(
        ClientSpec(CLIENT, tmp_path / "repo", extra={"review_gate": "manual"})
    )
    watched = (project, marker, orchestrator_config_file())
    before = [path.read_bytes() for path in watched]
    client = load_clients()[CLIENT].model_dump()

    _apply(*selected)

    assert [path.read_bytes() for path in watched] == before
    after = load_clients()[CLIENT].model_dump()
    assert {key for key in after if after[key] != client[key]} <= STOP_KEYS
    assert sorted(p.name for p in (tmp_path / "repo").iterdir()) == [".claude", ".git"]
