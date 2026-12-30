"""A fake cw-operator registry client for proxy tests (#3979, R9).

``FakeRegistryClient`` implements :class:`cw.operator_client.RegistryApi`
without a server. Pass ``fake.factory`` as ``run_proxy(registry_client=...)``
or ``OperatorProxySession(registry_client=...)``: it records the
``(base_url, connection_id)`` the proxy built it with and returns the same
fake, so a test can script answers and read the calls afterwards. No test may
let a proxy reach the default ``127.0.0.1:8789``, which may be a live server.

Scripting: each ``put_results`` entry answers one ``put_scope`` call in order
(a view to return or a ``RegistryError`` to raise); once they are used up, a
PUT is answered with a view echoing the request. ``status_result`` works the
same way for ``status``. ``status_gate``, when set, blocks ``status`` on its
worker thread until it is set, to model a hung HTTP call.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.models.subscription import (
    Mark,
    StatusView,
    SubscriptionView,
    short_id,
)
from cw.operator_client import RegistryError

if TYPE_CHECKING:
    from cw.models.subscription import MarkRequest, SubscriptionRequest

FAKE_CONNECTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass
class FakeRegistryClient:
    """A scripted, recording :class:`~cw.operator_client.RegistryApi`."""

    put_results: list[SubscriptionView | RegistryError] = field(default_factory=list)
    status_result: StatusView | RegistryError | None = None
    mark_error: RegistryError | None = None
    status_gate: threading.Event | None = None
    calls: list[tuple[str, object]] = field(default_factory=list)
    base_url: str | None = None
    connection_id: str = ""
    marks: list[Mark] = field(default_factory=list)
    _view: SubscriptionView | None = None

    def factory(self, base_url: str, connection_id: str) -> FakeRegistryClient:
        """The ``registry_client=`` factory: records its arguments, returns self."""
        self.base_url = base_url
        self.connection_id = connection_id
        return self

    def calls_named(self, name: str) -> list[object]:
        return [arg for call, arg in self.calls if call == name]

    def _echo(self, request: SubscriptionRequest) -> SubscriptionView:
        return SubscriptionView(
            connection_id=short_id(self.connection_id),
            client=request.client,
            lanes=sorted(request.lanes),
            tickets=sorted(request.tickets),
            marks=list(self.marks),
            connected_at=FAKE_CONNECTED_AT,
        )

    def put_scope(self, request: SubscriptionRequest) -> SubscriptionView:
        self.calls.append(("put_scope", request))
        if self.put_results:
            result = self.put_results.pop(0)
            if isinstance(result, RegistryError):
                raise result
            self._view = result
            return result
        self._view = self._echo(request)
        return self._view

    def status(self) -> StatusView:
        self.calls.append(("status", None))
        if self.status_gate is not None:
            self.status_gate.wait()
        if isinstance(self.status_result, RegistryError):
            raise self.status_result
        if self.status_result is not None:
            return self.status_result
        subscription = self._view or SubscriptionView(
            connection_id=short_id(self.connection_id),
            client=None,
            lanes=[],
            tickets=[],
            marks=[],
            connected_at=FAKE_CONNECTED_AT,
        )
        return StatusView(subscription=subscription, rows=[], peers=[])

    def _mark_change(self, name: str, request: MarkRequest) -> list[Mark]:
        self.calls.append((name, request))
        if self.mark_error is not None:
            raise self.mark_error
        return list(self.marks)

    def mark(self, request: MarkRequest) -> list[Mark]:
        if self.mark_error is None:
            self.marks.append(
                Mark(
                    client=(self._view.client if self._view else None) or "",
                    ticket=request.ticket,
                    pr=request.pr,
                    marked_at=FAKE_CONNECTED_AT,
                )
            )
        return self._mark_change("mark", request)

    def unmark(self, request: MarkRequest) -> list[Mark]:
        self.marks = [
            m for m in self.marks if (m.ticket, m.pr) != (request.ticket, request.pr)
        ]
        return self._mark_change("unmark", request)
