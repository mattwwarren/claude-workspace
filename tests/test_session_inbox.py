"""Tests for cw.session_inbox — the per-session operator mailbox (#2212)."""

from __future__ import annotations

import fcntl
import json
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from cw import session_inbox
from cw.exceptions import CwError, UnknownInboxMessageError
from cw.models import SessionInboxMessage

_SESSION = "abc12345"


class TestPaths:
    def test_inbox_path_is_session_scoped(self, tmp_config_dir: Path) -> None:
        path = session_inbox.inbox_path(_SESSION)
        assert path.parent == tmp_config_dir / ".local" / "share" / "cw" / "inboxes" / (
            _SESSION
        )
        assert path.name == "inbox.jsonl"

    def test_inbox_path_is_not_the_global_event_inbox(
        self, tmp_config_dir: Path
    ) -> None:
        from cw import events

        assert session_inbox.inbox_path(_SESSION) != events.inbox_path()

    def test_two_sessions_get_distinct_inboxes(self, tmp_config_dir: Path) -> None:
        assert session_inbox.inbox_path("aaaa1111") != session_inbox.inbox_path(
            "bbbb2222"
        )

    @pytest.mark.parametrize(
        "bad",
        ["../escape", "a/b", "", ".", "..", "with space", "semi;colon"],
    )
    def test_rejects_unsafe_session_id(self, tmp_config_dir: Path, bad: str) -> None:
        with pytest.raises(CwError):
            session_inbox.inbox_path(bad)


class TestAppendAndRead:
    def test_append_returns_validated_message(self, tmp_config_dir: Path) -> None:
        msg = session_inbox.append_message(_SESSION, author="matt", body="hello")
        assert isinstance(msg, SessionInboxMessage)
        assert msg.author == "matt"
        assert msg.body == "hello"
        assert msg.id
        assert msg.created_at.tzinfo is not None

    def test_round_trip_preserves_order(self, tmp_config_dir: Path) -> None:
        first = session_inbox.append_message(_SESSION, author="matt", body="one")
        second = session_inbox.append_message(_SESSION, author="matt", body="two")
        read = session_inbox.read_messages(_SESSION)
        assert [m.id for m in read] == [first.id, second.id]
        assert [m.body for m in read] == ["one", "two"]

    def test_message_ids_are_unique(self, tmp_config_dir: Path) -> None:
        ids = {
            session_inbox.append_message(_SESSION, author="m", body=str(i)).id
            for i in range(10)
        }
        assert len(ids) == 10

    def test_read_messages_on_missing_inbox_returns_empty(
        self, tmp_config_dir: Path
    ) -> None:
        assert session_inbox.read_messages("nosuchid") == []

    def test_append_is_jsonl(self, tmp_config_dir: Path) -> None:
        session_inbox.append_message(_SESSION, author="matt", body="hello")
        lines = session_inbox.inbox_path(_SESSION).read_text().splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["body"] == "hello"

    def test_concurrent_appends_do_not_corrupt(self, tmp_config_dir: Path) -> None:
        """Mirrors test_events.py's _inbox_lock coverage."""
        errors: list[BaseException] = []

        def _append(n: int) -> None:
            try:
                session_inbox.append_message(_SESSION, author="t", body=f"m{n}")
            except BaseException as exc:  # noqa: BLE001 - recorded, re-raised below
                errors.append(exc)

        threads = [threading.Thread(target=_append, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        read = session_inbox.read_messages(_SESSION)
        assert len(read) == 12
        assert {m.body for m in read} == {f"m{i}" for i in range(12)}

    def test_tolerates_malformed_trailing_line(self, tmp_config_dir: Path) -> None:
        session_inbox.append_message(_SESSION, author="matt", body="good")
        path = session_inbox.inbox_path(_SESSION)
        with path.open("a") as f:
            f.write('{"id": "torn", "body"')
        read = session_inbox.read_messages(_SESSION)
        assert [m.body for m in read] == ["good"]

    def test_interior_corruption_raises(self, tmp_config_dir: Path) -> None:
        session_inbox.append_message(_SESSION, author="matt", body="good")
        path = session_inbox.inbox_path(_SESSION)
        lines = path.read_text().splitlines()
        path.write_text("{not json\n" + lines[0] + "\n")
        with pytest.raises(json.JSONDecodeError):
            session_inbox.read_messages(_SESSION)

    def test_a_complete_but_schema_invalid_trailing_record_raises(
        self, tmp_config_dir: Path
    ) -> None:
        """Well-formed JSON, wrong shape -- not a torn write, real corruption.

        A torn write fails to *parse*; this line parses fine and fails
        *validation*, so it must not be silently dropped the way a truncated
        line is (#2212 review finding 5) -- a corrupt operator answer must
        stay loud, not vanish with a log line.
        """
        session_inbox.append_message(_SESSION, author="matt", body="good")
        path = session_inbox.inbox_path(_SESSION)
        with path.open("a") as f:
            f.write(json.dumps({"id": "partial"}) + "\n")
        with pytest.raises(ValidationError):
            session_inbox.read_messages(_SESSION)

    def test_interior_record_that_fails_validation_raises(
        self, tmp_config_dir: Path
    ) -> None:
        session_inbox.append_message(_SESSION, author="matt", body="good")
        path = session_inbox.inbox_path(_SESSION)
        line = path.read_text().splitlines()[0]
        path.write_text(json.dumps({"id": "partial"}) + "\n" + line + "\n")
        with pytest.raises(ValidationError):
            session_inbox.read_messages(_SESSION)

    def test_blank_lines_are_skipped(self, tmp_config_dir: Path) -> None:
        session_inbox.append_message(_SESSION, author="matt", body="good")
        path = session_inbox.inbox_path(_SESSION)
        path.write_text("\n" + path.read_text() + "\n\n")
        assert [m.body for m in session_inbox.read_messages(_SESSION)] == ["good"]

    @pytest.mark.parametrize(
        "separator", ["\u2028", "\u2029", "\x85"], ids=["u2028", "u2029", "u0085"]
    )
    def test_unicode_line_separator_in_a_body_does_not_split_the_record(
        self, tmp_config_dir: Path, separator: str
    ) -> None:
        """JSON leaves these unescaped, and ``str.splitlines`` breaks on them."""
        body = f"before{separator}after"
        first = session_inbox.append_message(_SESSION, author="m", body=body)
        second = session_inbox.append_message(_SESSION, author="m", body="last")

        assert session_inbox.read_messages(_SESSION) == [first, second]
        assert session_inbox.read_unconsumed(_SESSION) == [first, second]
        assert session_inbox.acknowledge(_SESSION, first.id) == first.id
        assert session_inbox.read_unconsumed(_SESSION) == [second]

    def test_unicode_line_separator_does_not_block_acknowledge(
        self, tmp_config_dir: Path
    ) -> None:
        """``acknowledge`` parses the file itself, so it is pinned on its own."""
        first = session_inbox.append_message(_SESSION, author="m", body="a\u2028b\x85c")
        session_inbox.append_message(_SESSION, author="m", body="last")
        assert session_inbox.acknowledge(_SESSION, first.id) == first.id

    def test_read_unconsumed_on_an_empty_inbox(self, tmp_config_dir: Path) -> None:
        assert session_inbox.read_unconsumed("nosuchid") == []


class TestCursor:
    def test_no_cursor_reads_everything(self, tmp_config_dir: Path) -> None:
        session_inbox.append_message(_SESSION, author="m", body="one")
        session_inbox.append_message(_SESSION, author="m", body="two")
        assert [m.body for m in session_inbox.read_unconsumed(_SESSION)] == [
            "one",
            "two",
        ]

    def test_advance_cursor_hides_consumed_messages(self, tmp_config_dir: Path) -> None:
        first = session_inbox.append_message(_SESSION, author="m", body="one")
        session_inbox.append_message(_SESSION, author="m", body="two")
        session_inbox.advance_cursor(_SESSION, first.id)
        assert [m.body for m in session_inbox.read_unconsumed(_SESSION)] == ["two"]

    def test_load_cursor_round_trips(self, tmp_config_dir: Path) -> None:
        msg = session_inbox.append_message(_SESSION, author="m", body="one")
        assert session_inbox.load_cursor(_SESSION) is None
        session_inbox.advance_cursor(_SESSION, msg.id)
        assert session_inbox.load_cursor(_SESSION) == msg.id

    def test_replay_is_idempotent_via_cursor_not_truncation(
        self, tmp_config_dir: Path
    ) -> None:
        """Re-applying a consumed message changes the cursor file, not the inbox."""
        first = session_inbox.append_message(_SESSION, author="m", body="one")
        inbox_bytes = session_inbox.inbox_path(_SESSION).read_bytes()
        session_inbox.advance_cursor(_SESSION, first.id)
        assert session_inbox.read_unconsumed(_SESSION) == []
        # Inbox is append-only: consumption never rewrites it.
        assert session_inbox.inbox_path(_SESSION).read_bytes() == inbox_bytes
        session_inbox.advance_cursor(_SESSION, first.id)
        assert session_inbox.read_unconsumed(_SESSION) == []

    def test_unknown_cursor_replays_from_start(self, tmp_config_dir: Path) -> None:
        """At-least-once contract, mirroring events.read_events."""
        session_inbox.append_message(_SESSION, author="m", body="one")
        session_inbox.advance_cursor(_SESSION, "cursor-that-was-pruned")
        assert [m.body for m in session_inbox.read_unconsumed(_SESSION)] == ["one"]

    def test_read_unconsumed_reads_inbox_and_cursor_under_one_lock(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cursor newer than the message list would replay consumed messages.

        Reading the two apart lets an append plus an acknowledgement land in
        between, so the cursor names an id the earlier list does not hold.
        """
        session_inbox.append_message(_SESSION, author="m", body="one")
        lock_path = session_inbox.session_inbox_dir(_SESSION) / ".inbox.lock"
        real_load_cursor = session_inbox.load_cursor
        lock_held: list[bool] = []

        def _probing_load_cursor(session_id: str) -> str | None:
            with lock_path.open("a") as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held.append(True)
                else:
                    lock_held.append(False)
                    fcntl.flock(probe, fcntl.LOCK_UN)
            return real_load_cursor(session_id)

        monkeypatch.setattr(session_inbox, "load_cursor", _probing_load_cursor)

        assert [m.body for m in session_inbox.read_unconsumed(_SESSION)] == ["one"]
        assert lock_held == [True]

    def test_cursor_is_session_scoped(self, tmp_config_dir: Path) -> None:
        first = session_inbox.append_message("aaaa1111", author="m", body="a")
        session_inbox.append_message("bbbb2222", author="m", body="b")
        session_inbox.advance_cursor("aaaa1111", first.id)
        assert session_inbox.read_unconsumed("aaaa1111") == []
        assert [m.body for m in session_inbox.read_unconsumed("bbbb2222")] == ["b"]


def _append_three() -> list[SessionInboxMessage]:
    return [
        session_inbox.append_message(_SESSION, author="m", body=body)
        for body in ("one", "two", "three")
    ]


def _cursor_file() -> Path:
    return session_inbox.session_inbox_dir(_SESSION) / "cursor.json"


class TestAcknowledge:
    def test_acknowledge_advances_cursor_cumulatively(
        self, tmp_config_dir: Path
    ) -> None:
        _first, second, third = _append_three()
        assert session_inbox.acknowledge(_SESSION, second.id) == second.id
        assert [m.id for m in session_inbox.read_unconsumed(_SESSION)] == [third.id]

    def test_acknowledge_unknown_id_is_refused_and_cursor_unchanged(
        self, tmp_config_dir: Path
    ) -> None:
        first, _second, _third = _append_three()
        session_inbox.acknowledge(_SESSION, first.id)
        with pytest.raises(UnknownInboxMessageError):
            session_inbox.acknowledge(_SESSION, "nosuchid")
        assert session_inbox.load_cursor(_SESSION) == first.id

    def test_acknowledge_never_rewinds(self, tmp_config_dir: Path) -> None:
        first, _second, third = _append_three()
        session_inbox.acknowledge(_SESSION, third.id)
        assert session_inbox.acknowledge(_SESSION, first.id) == third.id
        assert session_inbox.load_cursor(_SESSION) == third.id

    def test_acknowledge_repeat_is_noop(self, tmp_config_dir: Path) -> None:
        first, _second, _third = _append_three()
        session_inbox.acknowledge(_SESSION, first.id)
        before = _cursor_file().read_bytes()
        assert session_inbox.acknowledge(_SESSION, first.id) == first.id
        assert _cursor_file().read_bytes() == before

    def test_acknowledge_over_a_stale_cursor_writes_the_target(
        self, tmp_config_dir: Path
    ) -> None:
        first, _second, _third = _append_three()
        session_inbox.advance_cursor(_SESSION, "pruned-id")
        assert session_inbox.acknowledge(_SESSION, first.id) == first.id
        assert session_inbox.load_cursor(_SESSION) == first.id

    def test_unacknowledged_message_is_redelivered_with_same_id(
        self, tmp_config_dir: Path
    ) -> None:
        sent = [m.id for m in _append_three()]
        assert [m.id for m in session_inbox.read_unconsumed(_SESSION)] == sent
        assert [m.id for m in session_inbox.read_unconsumed(_SESSION)] == sent

    def test_acknowledge_leaves_inbox_jsonl_unchanged(
        self, tmp_config_dir: Path
    ) -> None:
        _first, second, _third = _append_three()
        before = session_inbox.inbox_path(_SESSION).read_bytes()
        session_inbox.acknowledge(_SESSION, second.id)
        assert session_inbox.inbox_path(_SESSION).read_bytes() == before


def _servers_dir() -> Path:
    return session_inbox.session_inbox_dir(_SESSION) / "servers"


def _plant_marker(name: str) -> Path:
    _servers_dir().mkdir(parents=True, exist_ok=True)
    marker = _servers_dir() / name
    marker.touch()
    return marker


class TestServerPresence:
    def test_server_present_false_without_marker(self, tmp_config_dir: Path) -> None:
        assert session_inbox.server_present(_SESSION) is False
        assert not session_inbox.session_inbox_dir(_SESSION).exists()

    def test_server_present_true_while_held_false_after_release(
        self, tmp_config_dir: Path
    ) -> None:
        with session_inbox.hold_server_presence(_SESSION):
            assert session_inbox.server_present(_SESSION) is True
            # The probe itself must not have removed the live marker.
            assert session_inbox.server_present(_SESSION) is True
        assert list(_servers_dir().iterdir()) == []
        assert session_inbox.server_present(_SESSION) is False

    def test_server_present_with_two_holders_stays_true_after_one_releases(
        self, tmp_config_dir: Path
    ) -> None:
        with session_inbox.hold_server_presence(_SESSION):
            with session_inbox.hold_server_presence(_SESSION):
                assert len(list(_servers_dir().iterdir())) == 2
            assert session_inbox.server_present(_SESSION) is True
        assert session_inbox.server_present(_SESSION) is False

    def test_server_present_removes_a_stale_marker(self, tmp_config_dir: Path) -> None:
        marker = _plant_marker("dead.lock")
        assert session_inbox.server_present(_SESSION) is False
        assert not marker.exists()

    def test_server_present_clears_every_dead_marker_beside_a_live_one(
        self, tmp_config_dir: Path
    ) -> None:
        dead = [_plant_marker(f"dead{i}.lock") for i in range(3)]
        with session_inbox.hold_server_presence(_SESSION):
            assert session_inbox.server_present(_SESSION) is True
            assert not any(marker.exists() for marker in dead)

    def test_server_present_ignores_an_unpublished_marker(
        self, tmp_config_dir: Path
    ) -> None:
        marker = _plant_marker(".half.tmp")
        with marker.open("w") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            assert session_inbox.server_present(_SESSION) is False
        assert session_inbox.server_present(_SESSION) is False
        assert marker.exists()

    def test_server_present_not_fooled_by_another_prober(
        self, tmp_config_dir: Path
    ) -> None:
        marker = _plant_marker("dead.lock")
        with marker.open("rb") as other:
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            assert session_inbox.server_present(_SESSION) is False

    def test_server_present_tolerates_a_marker_removed_mid_probe(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The holder may unlink its marker between the listing and the open."""
        marker = _plant_marker("gone.lock")
        real_iterdir = Path.iterdir

        def _list_then_remove(path: Path) -> list[Path]:
            entries = list(real_iterdir(path))
            marker.unlink(missing_ok=True)
            return entries

        monkeypatch.setattr(Path, "iterdir", _list_then_remove)
        assert session_inbox.server_present(_SESSION) is False

    def test_server_present_answers_when_a_stale_marker_cannot_be_removed(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _plant_marker("dead.lock")

        def _denied(_path: Path, *, missing_ok: bool = False) -> None:
            raise PermissionError

        monkeypatch.setattr(Path, "unlink", _denied)
        assert session_inbox.server_present(_SESSION) is False

    def test_failed_publication_leaves_no_file_behind(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(_source: Path, _target: Path) -> Path:
            raise PermissionError

        monkeypatch.setattr(Path, "rename", _fail)
        with (
            pytest.raises(PermissionError),
            session_inbox.hold_server_presence(_SESSION),
        ):
            pytest.fail("the block must not run without a published marker")
        assert list(_servers_dir().iterdir()) == []

    def test_marker_is_locked_before_it_is_published(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_rename = Path.rename
        seen: list[str] = []

        def _spy(source: Path, target: Path) -> Path:
            with source.open("rb") as probe, pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            seen.append(target.name)
            return real_rename(source, target)

        monkeypatch.setattr(Path, "rename", _spy)
        with session_inbox.hold_server_presence(_SESSION):
            assert [p.name for p in _servers_dir().iterdir()] == seen
        assert len(seen) == 1
        assert seen[0].endswith(".lock")


class TestSessionInboxMessageModel:
    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            SessionInboxMessage.model_validate(
                {
                    "id": "x",
                    "created_at": "2026-09-22T00:00:00Z",
                    "author": "m",
                    "body": "b",
                    "unexpected": 1,
                }
            )

    def test_naive_datetime_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SessionInboxMessage.model_validate(
                {
                    "id": "x",
                    "created_at": "2026-09-22T00:00:00",
                    "author": "m",
                    "body": "b",
                }
            )

    def test_empty_body_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SessionInboxMessage.model_validate(
                {
                    "id": "x",
                    "created_at": "2026-09-22T00:00:00Z",
                    "author": "m",
                    "body": "",
                }
            )

    def test_is_frozen(self) -> None:
        msg = SessionInboxMessage.model_validate(
            {
                "id": "x",
                "created_at": "2026-09-22T00:00:00Z",
                "author": "m",
                "body": "b",
            }
        )
        with pytest.raises(ValidationError):
            msg.body = "changed"
