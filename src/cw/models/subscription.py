"""Wire models for the cw-operator subscription registry (#3979).

Imported by submodule path (``cw.models.subscription``) and not re-exported
from ``cw.models``, the same convention as ``pr_channel_event.py``. The
registry is in memory on the queue-events server, one entry per cw-operator
proxy connection; these are the bodies its ``/operator/...`` routes take and
return, and what the proxy's tools hand back to the session.

Every ``connection_id`` the server returns is the first 8 characters of the
id (:data:`SHORT_ID_LEN`); only the proxy holds the full id.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Final, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from cw.models.enums.queue_status import QueueItemStatus

SHORT_ID_LEN: Final = 8

_BLANK_TICKET = "ticket id is blank after removing a leading '#'"


def canonical_ticket(raw: str) -> str:
    """*raw* without surrounding blanks or a leading ``#`` (``#12`` -> ``12``)."""
    return raw.strip().lstrip("#")


def short_id(connection_id: str) -> str:
    """The 8-character form of *connection_id* the server returns and logs."""
    return connection_id[:SHORT_ID_LEN]


def _canonical_nonblank(raw: str) -> str:
    value = canonical_ticket(raw)
    if not value:
        raise ValueError(_BLANK_TICKET)
    return value


class SubscriptionRequest(BaseModel):
    """``PUT /operator/subscriptions/{id}``: replace a connection's scope.

    ``client: null`` subscribes to nothing; lanes or tickets need a client.
    Empty lanes and tickets with a client mean the whole client.
    """

    model_config = ConfigDict(extra="forbid")

    client: str | None
    lanes: list[str] = Field(default_factory=list)
    tickets: list[str] = Field(default_factory=list)

    @field_validator("client")
    @classmethod
    def _client_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            msg = "client is blank"
            raise ValueError(msg)
        return value

    @field_validator("lanes")
    @classmethod
    def _lanes_not_blank(cls, value: list[str]) -> list[str]:
        if any(not lane.strip() for lane in value):
            msg = "a lane is blank"
            raise ValueError(msg)
        return value

    @field_validator("tickets")
    @classmethod
    def _canonical_tickets(cls, value: list[str]) -> list[str]:
        return [_canonical_nonblank(ticket) for ticket in value]

    @model_validator(mode="after")
    def _narrowing_needs_client(self) -> Self:
        if self.client is None and (self.lanes or self.tickets):
            msg = "lanes and tickets need a client"
            raise ValueError(msg)
        return self


class MarkRequest(BaseModel):
    """``PUT``/``DELETE .../marks``: exactly one of a ticket or a PR number."""

    model_config = ConfigDict(extra="forbid")

    ticket: str | None = None
    pr: StrictInt | None = None

    @field_validator("ticket")
    @classmethod
    def _canonical(cls, value: str | None) -> str | None:
        return None if value is None else _canonical_nonblank(value)

    @field_validator("pr")
    @classmethod
    def _positive(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            msg = "pr must be a positive PR number"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.ticket is None) == (self.pr is None):
            msg = "pass exactly one of ticket or pr"
            raise ValueError(msg)
        return self


class Mark(BaseModel):
    """An advisory "I am working on this" note, in one client's namespace."""

    model_config = ConfigDict(frozen=True)

    client: str
    ticket: str | None
    pr: int | None
    marked_at: datetime


class SubscriptionView(BaseModel):
    """One connection's scope and marks; ``connection_id`` is 8 characters."""

    connection_id: str
    client: str | None
    lanes: list[str]
    tickets: list[str]
    marks: list[Mark]
    connected_at: datetime


class RowState(StrEnum):
    """Why a row is listed by ``status``."""

    PARKED = "parked"
    STUCK = "stuck"


class StatusRow(BaseModel):
    """One parked or stuck dev-queue row in a connection's scope."""

    ticket_id: str
    client: str
    lane: str
    state: RowState
    status: QueueItemStatus
    disposition: str | None
    held: bool
    code: str | None
    reason: str | None
    next_command: str | None
    pr_url: str | None
    marked_by: list[str]


class StatusView(BaseModel):
    """``GET /operator/subscriptions/{id}``; ``note`` is set by the proxy only."""

    subscription: SubscriptionView
    rows: list[StatusRow]
    peers: list[SubscriptionView]
    note: str | None = None


class PresenceView(BaseModel):
    """``GET /operator/presence``: whether any live connection would get the push."""

    present: bool
