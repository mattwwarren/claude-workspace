"""Write one client's queue stops after a guided run, and undo that (#4424).

The person picks the stages cw may run without a stop. This module turns the
choice into edits of ``impl_gate``, ``review_gate`` and ``finalize_gate`` in
``clients.yaml``, and nothing else: no merge setting, no ``orchestrator.yaml``,
no other client (ADR-0026, ADR-0027). ``cw lane set`` refuses these keys on
purpose, so this writer is separate and its commands are run by a person.

:func:`propose` is a pure read. :func:`apply` and :func:`undo` hold the sessions,
dev-queue and clients locks, in that order, and refuse while the client has work
in flight, because a queued ticket reads its stops from the live file.

The undo record, ``config_dir()/automation-records/<client>.json``, keeps each
changed key's value from before. Undo is per key, so an unrelated edit to the
file survives it.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, TypedDict

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError
from ruamel.yaml.error import YAMLError

from cw.atomic import atomic_write_bytes, atomic_write_text
from cw.cli._clients_doc import parse_clients_doc, render_clients_doc
from cw.cli.config_stops import effective_stops, finalize_stop_applies
from cw.config import (
    _lookup_client,
    clients_file,
    clients_lock,
    load_orchestrator_config,
    parse_clients_text,
    refuse_real_state_write,
    sessions_lock,
)
from cw.dev_queue import dev_queue_lock
from cw.exceptions import CwError
from cw.executor import resolve_pipeline_stages
from cw.models import Stage, TicketTask
from cw.setup_record import automation_record_path, busy_work
from cw.stage_stops import unenforceable_stops

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator
    from pathlib import Path

    from ruamel.yaml.comments import CommentedMap

    from cw.cli.config_stops import StopValue
    from cw.models import ClientConfig, LaneConfig, OrchestratorConfig

type StopKey = Literal["impl_gate", "review_gate", "finalize_gate"]
type StopStage = Literal["implement", "review", "finalize"]
type _Stop = Literal["manual"] | None

#: The stages a person can choose, in pipeline order. ``plan`` has no queue stop.
STAGES: Final = ("plan", "implement", "review", "finalize")
_KEYS: Final[dict[StopStage, StopKey]] = {
    "implement": "impl_gate",
    "review": "review_gate",
    "finalize": "finalize_gate",
}
_MANUAL: Final = "manual"
_RECORD_MODE = 0o600
#: A line width no setting reaches, so a long path is not rewritten.
_NO_WRAP = 10_000

# A removed key is first given this value and its rendered line is then dropped:
# ruamel hangs the comment lines below a key on that key, so deleting the key
# would delete the next entry's comment with it.
_DROPPED = "cw-dropped-key"
_DROPPED_LINE = re.compile(rf"(?P<dash> *- +)? *\w+: {_DROPPED}(?: .*)?$")

_NOTE_REQUEUE = (
    "A failed or cancelled ticket picks up these settings if it is requeued later."
)
_NOTE_TICKET = (
    "Ticket-level settings (--hold-finalize, --signoff, scope_hint: large) are not"
    " shown and still stop a ticket."
)
_NOTE_MONOLITH = (
    "cw spawn refuses the /auto-dev monolith for a client with impl_gate or"
    " review_gate."
)
_NOTE_GLOBAL_FINALIZE = (
    "default_finalize_gate in orchestrator.yaml already stops before finalize, so no"
    " client key is written."
)
_DIGEST_MISMATCH = (
    "clients.yaml or the selection differs from the preview; run cw guided preview"
    " again. Nothing was changed."
)


class Change(BaseModel):
    """One stop key's value before and after; ``lane`` None is the client's key."""

    model_config = ConfigDict(extra="forbid")

    lane: str | None
    key: StopKey
    before: _Stop
    after: _Stop


class _Record(BaseModel):
    """The undo record: what each changed key held before cw changed it."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    changes: list[Change]


class StillStop(TypedDict):
    """A stop that stays at a boundary the person chose to automate."""

    lane: str
    boundary: StopStage
    key: str
    source: str


class Unenforceable(TypedDict):
    """A stop this choice would write that a lane's pipeline cannot apply."""

    lane: str
    key: str
    reason: str


class Kept(TypedDict):
    """A key undo leaves alone, because it no longer holds what apply wrote."""

    lane: str | None
    key: str
    current: _Stop
    expected: _Stop


class Blocking(TypedDict):
    """The client's work in flight."""

    rows: list[dict[str, str]]
    sessions: list[dict[str, str]]


@dataclass(frozen=True)
class Proposal:
    """What one choice of stages would change, computed from one file read."""

    path: Path
    selected: frozenset[str]
    old: bytes
    new: bytes
    changes: list[Change]
    before: ClientConfig
    after: ClientConfig
    config: OrchestratorConfig

    @property
    def diff(self) -> str:
        return _diff(self.path, self.old, self.new)

    @property
    def digest(self) -> str:
        """What ``--expect`` must equal for :func:`apply` to save this change."""
        return hashlib.sha256(self.old + b"\0" + self.new).hexdigest()

    @property
    def unenforceable(self) -> list[Unenforceable]:
        """The stops this choice writes that some lane has no place to apply."""
        written = {c.key for c in self.changes if c.after is not None}
        found: list[Unenforceable] = []
        for lane in self.after.effective_lanes:
            stages = _lane_stages(self.after, lane.name)
            found += [
                {"lane": lane.name, "key": gap.key, "reason": gap.problem}
                for gap in unenforceable_stops(self.after, lane.name, stages)
                if gap.key in written
            ]
            if "finalize_gate" in written and not finalize_stop_applies(stages):
                found.append(
                    {
                        "lane": lane.name,
                        "key": "finalize_gate",
                        "reason": "no_review_stage",
                    }
                )
        return found

    @property
    def still_stops(self) -> list[StillStop]:
        """Stops this change does not remove from the selected boundaries."""
        found: list[StillStop] = []
        for lane in self.after.effective_lanes:
            stops = effective_stops(self.after, lane, self.config)
            at: list[tuple[StopStage, str, StopValue]] = [
                ("implement", "impl_gate", stops["impl"]),
                ("review", "review_gate", stops["review"]),
            ]
            if finalize_stop_applies(_lane_stages(self.after, lane.name)):
                final = stops["finalize"]
                at += [
                    ("finalize", "finalize_gate", final["finalize_gate"]),
                    ("finalize", "signoff", final["signoff"]),
                ]
            found += [
                {
                    "lane": lane.name,
                    "boundary": stage,
                    "key": key,
                    "source": stop["source"],
                }
                for stage, key, stop in at
                if stage in self.selected and stop["value"] is not None
            ]
        return found

    @property
    def notes(self) -> list[str]:
        layers = _layers(self.after).values()
        notes = [_NOTE_REQUEUE, _NOTE_TICKET]
        if any(layer.impl_gate or layer.review_gate for layer in layers):
            notes.append(_NOTE_MONOLITH)
        if (
            "finalize" not in self.selected
            and self.after.finalize_gate is None
            and self.config.default_finalize_gate == _MANUAL
        ):
            notes.append(_NOTE_GLOBAL_FINALIZE)
        return notes


class Applied(NamedTuple):
    """A saved change, or an unchanged one with no ``changes``."""

    proposal: Proposal
    record_path: Path | None


class Undone(NamedTuple):
    """What an undo restored, or would restore."""

    path: Path
    diff: str
    changes: list[Change]
    kept: list[Kept]
    blocking: Blocking


def _lane_stages(client: ClientConfig, lane: str) -> list[Stage]:
    # ticket_id="" is the documented "no associated ticket" sentinel.
    probe = TicketTask(ticket_id="", client=client.name, lane=lane, stage=Stage.REVIEW)
    return resolve_pipeline_stages(probe, client)


def _diff(path: Path, old: bytes, new: bytes) -> str:
    before, after = (data.decode().splitlines(keepends=True) for data in (old, new))
    return "".join(difflib.unified_diff(before, after, str(path), str(path)))


# --- The edit -------------------------------------------------------------------


def _layers(client: ClientConfig) -> dict[str | None, ClientConfig | LaneConfig]:
    """Where a stop key can sit: the client under None, then each declared lane."""
    return {None: client, **{lane.name: lane for lane in client.lanes}}


def _wanted(
    client: ClientConfig, selected: Collection[str], config: OrchestratorConfig
) -> list[Change]:
    """The keys to change so that exactly the stages not selected have a stop."""
    changes: list[Change] = []
    for stage, key in _KEYS.items():
        current: _Stop = getattr(client, key)
        if stage in selected:
            changes += [
                Change(lane=lane, key=key, before=_MANUAL, after=None)
                for lane, layer in _layers(client).items()
                if getattr(layer, key) is not None
            ]
        elif current is None and not (
            stage == "finalize" and config.default_finalize_gate == _MANUAL
        ):
            changes.append(Change(lane=None, key=key, before=None, after=_MANUAL))
    return changes


def _set_key(entry: CommentedMap, key: str, value: _Stop) -> None:
    if value is not None and key in entry:
        entry[key] = value
    elif value is not None:
        first = next(iter(entry))
        # Below the first line, unless a comment or a nested block follows it.
        plain = first not in entry.ca.items and not isinstance(
            entry[first], (dict, list)
        )
        entry.insert(int(plain), key, value)
    elif entry.fa.flow_style():
        del entry[key]  # has no line of its own
    else:
        entry[key] = _DROPPED


def _drop_marked(text: str) -> str:
    """*text* without its marked lines; a list dash moves to the next key."""
    kept: list[str] = []
    dash = ""
    for line in text.splitlines(keepends=True):
        marked = _DROPPED_LINE.match(line.rstrip("\n"))
        if marked:
            dash = dash or marked["dash"] or ""
        elif dash and line.strip() and not line.lstrip().startswith("#"):
            kept.append(dash + line.lstrip(" "))
            dash = ""
        else:
            kept.append(line)
    return "".join(kept)


def _comment_lines(text: str) -> Counter[str]:
    """The lines of *text* that hold only a comment."""
    return Counter(s for s in map(str.strip, text.splitlines()) if s.startswith("#"))


def _edited(text: str, path: Path, name: str, changes: Iterable[Change]) -> str:
    """*text* with *changes* made in *name*'s entry, comments kept."""
    rt, doc = parse_clients_doc(text, path)
    rt.width = _NO_WRAP
    client = doc["clients"][name]
    for change in changes:
        entry = client
        if change.lane is not None:
            entry = next(e for e in client["lanes"] if e["name"] == change.lane)
        _set_key(entry, change.key, change.after)
    return _drop_marked(render_clients_doc(rt, doc))


def _expected(client: ClientConfig, changes: Iterable[Change]) -> ClientConfig:
    """*client* with exactly *changes* made."""
    expected = client.model_copy(deep=True)
    layers = _layers(expected)
    for change in changes:
        setattr(layers[change.lane], change.key, change.after)
    return expected


def _edit(
    path: Path,
    old: bytes,
    clients: dict[str, ClientConfig],
    name: str,
    changes: list[Change],
) -> tuple[bytes, ClientConfig]:
    """The new file bytes and client, refused if anything else would change.

    A YAML alias or merge key can make one line belong to several entries. The
    edited text is parsed as cw loads it and compared with the intended result.
    A lost comment line refuses too: ruamel drops those inside a flow mapping.
    """
    if not changes:
        return old, clients[name]
    wanted = {**clients, name: _expected(clients[name], changes)}
    try:
        text = _edited(old.decode(), path, name, changes)
        edited = parse_clients_text(text, path)
    except (YAMLError, yaml.YAMLError, CwError) as exc:
        raise _unsafe_edit(path) from exc
    if {n: c.model_dump() for n, c in edited.items()} != {
        n: c.model_dump() for n, c in wanted.items()
    }:
        raise _unsafe_edit(path)
    if _comment_lines(old.decode()) - _comment_lines(text):
        raise _unsafe_edit(path)
    return text.encode(), edited[name]


def _unsafe_edit(path: Path) -> CwError:
    return CwError(
        f"cw cannot change only these keys in {path}: a YAML alias, merge key or"
        " duplicate key ties them to other settings, or a comment would be lost; edit"
        " it by hand. Nothing was changed."
    )


def _read_clients(path: Path, name: str) -> tuple[bytes, dict[str, ClientConfig]]:
    try:
        old = path.read_bytes()
        clients = parse_clients_text(old.decode(), path)
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"could not read {path}: {type(exc).__name__}"
        raise CwError(msg) from exc
    _lookup_client(clients, name)
    return old, clients


def propose(name: str, selected: Collection[str]) -> Proposal:
    """The change that automates exactly the *selected* stages of client *name*."""
    path = clients_file()
    old, clients = _read_clients(path, name)
    config = load_orchestrator_config(create=False)
    changes = _wanted(clients[name], selected, config)
    new, after = _edit(path, old, clients, name, changes)
    return Proposal(
        path=path,
        selected=frozenset(selected),
        old=old,
        new=new,
        changes=changes,
        before=clients[name],
        after=after,
        config=config,
    )


# --- Work in flight ---------------------------------------------------------------


def work_in_flight(name: str) -> Blocking:
    """The client's unfinished queue rows and live sessions."""
    busy = busy_work(name, terminal_rows=False)
    return {
        "rows": [
            {"ticket_id": t.ticket_id, "status": t.status.value, "lane": t.lane}
            for t in busy.rows
        ],
        "sessions": [{"name": s.name, "status": s.status.value} for s in busy.sessions],
    }


def _refuse_in_flight(name: str, path: Path, changes: Iterable[Change]) -> None:
    blocking = work_in_flight(name)
    rows = ", ".join(f"{r['ticket_id']} ({r['status']})" for r in blocking["rows"])
    live = ", ".join(f"{s['name']} ({s['status']})" for s in blocking["sessions"])
    if not rows and not live:
        return
    parts = [f"client '{name}' has work in flight, so nothing was changed."]
    if rows:
        parts.append(f"Dev-queue rows: {rows}.")
    if live:
        parts.append(f"Sessions: {live}.")
    edits = ", ".join(
        f"set {change.key}: {_MANUAL} "
        + (
            f"under clients.{name}"
            if change.lane is None
            else f"on lane '{change.lane}' of clients.{name}"
        )
        for change in changes
        if change.after is not None
    )
    parts.append(
        "Finish or cancel them and run again, or restore the stops by hand: in"
        f" {path}, {edits}."
        if edits
        else "Finish or cancel them and run again. This change adds no stop, so there"
        " is none to restore by hand."
    )
    raise CwError(" ".join(parts))


@contextlib.contextmanager
def _write_locks() -> Iterator[None]:
    """The three locks a write needs, in rank order; no subprocess runs inside."""
    with (
        sessions_lock(bounded=True),
        dev_queue_lock(bounded=True),
        clients_lock(bounded=True),
    ):
        yield


# --- The record -------------------------------------------------------------------


def _record_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _load_record(path: Path) -> list[Change]:
    """The recorded changes; an absent record has none, a bad one is an error."""
    try:
        data = _record_bytes(path)
        return [] if data is None else _Record.model_validate_json(data).changes
    except (OSError, ValidationError) as exc:
        msg = (
            f"{path} is not a readable automation record; repair or remove it."
            " Nothing was changed."
        )
        raise CwError(msg) from exc


def _merged(recorded: Iterable[Change], changes: Iterable[Change]) -> list[Change]:
    """The record after *changes*: each key's oldest value that cw replaced.

    A key that no longer holds what cw last wrote was edited by hand, so the
    value found now replaces the recorded one. A key back at its first value has
    nothing to undo and leaves the record.
    """
    merged = {(c.lane, c.key): c for c in recorded}
    for change in changes:
        at = (change.lane, change.key)
        earlier = merged.get(at)
        if earlier is not None and earlier.after == change.before:
            merged[at] = change.model_copy(update={"before": earlier.before})
        else:
            merged[at] = change
    return [c for c in merged.values() if c.before != c.after]


def _write_record(path: Path, data: bytes | None) -> None:
    refuse_real_state_write(path)
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data, mode=_RECORD_MODE)


def _save(path: Path, text: str) -> None:
    refuse_real_state_write(path)
    try:
        atomic_write_text(path, text)
    except OSError as exc:
        msg = f"could not write {path}: {exc.strerror}. Nothing was changed."
        raise CwError(msg) from exc


# --- apply and undo ---------------------------------------------------------------


def apply(name: str, selected: Collection[str], expect: str | None) -> Applied:
    """Save the change *expect* was previewed for.

    A choice the file already matches is reported unchanged before the digest is
    compared, so repeating a saved apply is not an error. The record is written
    first, so a saved change always has an undo; if the file write then fails,
    the record goes back to what it was.
    """
    record_path = automation_record_path(name)
    with _write_locks():
        proposal = propose(name, selected)
        _refuse_in_flight(name, proposal.path, proposal.changes)
        if not proposal.changes:
            return Applied(proposal, record_path if record_path.exists() else None)
        for gap in proposal.unenforceable:
            msg = (
                f"cannot write {gap['key']} for lane '{gap['lane']}':"
                f" {gap['reason']}. Nothing was changed."
            )
            raise CwError(msg)
        if proposal.digest != expect:
            raise CwError(_DIGEST_MISMATCH)
        merged = _merged(_load_record(record_path), proposal.changes)
        record = _Record(schema_version=1, changes=merged)
        data = (record.model_dump_json(indent=2) + "\n").encode() if merged else None
        previous = _record_bytes(record_path)
        try:
            _write_record(record_path, data)
        except OSError as exc:
            msg = f"could not write {record_path}: {exc.strerror}. Nothing was changed."
            raise CwError(msg) from exc
        try:
            _save(proposal.path, proposal.new.decode())
        except CwError:
            _write_record(record_path, previous)
            raise
    return Applied(proposal, record_path if merged else None)


def undo(name: str, *, dry_run: bool = False) -> Undone:
    """Restore every recorded key that still holds what :func:`apply` wrote.

    *dry_run* takes no lock, writes nothing and reports work in flight instead of
    refusing.
    """
    if dry_run:
        return _undo(name, dry_run=True)
    with _write_locks():
        return _undo(name, dry_run=False)


def _undo(name: str, *, dry_run: bool) -> Undone:
    path = clients_file()
    record_path = automation_record_path(name)
    old, clients = _read_clients(path, name)
    restored: list[Change] = []
    kept: list[Kept] = []
    layers = _layers(clients[name])
    for change in _load_record(record_path):
        layer = layers.get(change.lane)
        current: _Stop = getattr(layer, change.key, None)
        if layer is not None and current == change.after:
            restored.append(
                change.model_copy(update={"before": current, "after": change.before})
            )
        else:
            kept.append(
                {
                    "lane": change.lane,
                    "key": change.key,
                    "current": current,
                    "expected": change.after,
                }
            )
    if not dry_run:
        _refuse_in_flight(name, path, restored)
    new, _after = _edit(path, old, clients, name, restored)
    if not dry_run:
        if restored:
            _save(path, new.decode())
        # A record left behind is harmless: no key holds its "after" any more.
        with contextlib.suppress(OSError):
            _write_record(record_path, None)
    return Undone(path, _diff(path, old, new), restored, kept, work_in_flight(name))
