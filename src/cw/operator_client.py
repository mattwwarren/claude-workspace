"""Client for the queue-events server's ``/operator/...`` registry routes (#3979).

Used by the cw-operator proxy (:mod:`cw.operator_proxy`) to register its
connection's scope and to serve the ``subscribe``, ``status``, ``mark`` and
``unmark`` tools. Plain stdlib ``http.client``: no new dependency, and it
ignores proxy environment variables, which must never see a loopback call.

Every failure raises :class:`RegistryError` with a machine ``code`` and a
``detail`` for the session. A server that cannot be reached, answers 404 (it
predates these routes) or sends an unreadable reply is always an error, never
an empty scope or an empty row list.
"""

from __future__ import annotations

import http.client
import json
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, TypeAdapter, ValidationError

from cw.exceptions import CwError
from cw.models.subscription import Mark, StatusView, SubscriptionView

if TYPE_CHECKING:
    from cw.models.subscription import MarkRequest, SubscriptionRequest

SERVER_UNREACHABLE: Final = "server_unreachable"
SERVER_UNSUPPORTED: Final = "server_unsupported"
BAD_REPLY: Final = "bad_reply"

DEFAULT_TIMEOUT_SECONDS: Final = 10.0
STATUS_TIMEOUT_SECONDS: Final = 60.0

_NOT_FOUND = 404
_FIRST_ERROR_STATUS = 400
_MARKS = TypeAdapter(list[Mark])


class RegistryError(CwError):
    """A registry call failed; *code* is the server's error code or a local one."""

    __slots__ = ("code", "detail", "status")

    def __init__(self, code: str, detail: str, *, status: int | None = None) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status


class RegistryApi(Protocol):
    """What the proxy needs from the registry (a fake implements it in tests)."""

    def put_scope(self, request: SubscriptionRequest) -> SubscriptionView: ...

    def status(self) -> StatusView: ...

    def mark(self, request: MarkRequest) -> list[Mark]: ...

    def unmark(self, request: MarkRequest) -> list[Mark]: ...


class RegistryClient:
    """:class:`RegistryApi` over HTTP for one connection id."""

    def __init__(
        self,
        base_url: str,
        connection_id: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        status_timeout: float = STATUS_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = base_url
        self._connection_id = connection_id
        self._timeout = timeout
        self._status_timeout = status_timeout

    @property
    def _scope_path(self) -> str:
        return f"/operator/subscriptions/{self._connection_id}"

    def put_scope(self, request: SubscriptionRequest) -> SubscriptionView:
        data = self._call("PUT", self._scope_path, request)
        return self._validate(SubscriptionView, data)

    def status(self) -> StatusView:
        data = self._call("GET", self._scope_path, None, timeout=self._status_timeout)
        return self._validate(StatusView, data)

    def mark(self, request: MarkRequest) -> list[Mark]:
        return self._marks(self._call("PUT", f"{self._scope_path}/marks", request))

    def unmark(self, request: MarkRequest) -> list[Mark]:
        return self._marks(self._call("DELETE", f"{self._scope_path}/marks", request))

    def _marks(self, data: object) -> list[Mark]:
        marks = data.get("marks") if isinstance(data, dict) else None
        try:
            return _MARKS.validate_python(marks)
        except ValidationError:
            raise RegistryError(BAD_REPLY, "the marks reply is malformed") from None

    @staticmethod
    def _validate[ModelT: BaseModel](model: type[ModelT], data: object) -> ModelT:
        try:
            return model.model_validate(data)
        except ValidationError:
            detail = f"the {model.__name__} reply is malformed"
            raise RegistryError(BAD_REPLY, detail) from None

    def _call(
        self,
        method: str,
        path: str,
        body: BaseModel | None,
        *,
        timeout: float | None = None,
    ) -> object:
        status, raw = self._send(method, path, body, timeout or self._timeout)
        if status == _NOT_FOUND:
            raise RegistryError(
                SERVER_UNSUPPORTED,
                f"the channel server at {self._base_url} has no subscription "
                "routes (it is an older cw); restart `cw queue-channel serve`",
                status=status,
            )
        try:
            data: Any = json.loads(raw)
        except ValueError:
            detail = f"HTTP {status} with a reply that is not JSON"
            raise RegistryError(BAD_REPLY, detail, status=status) from None
        if status >= _FIRST_ERROR_STATUS:
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                detail = str(data.get("detail", ""))
                raise RegistryError(data["error"], detail, status=status)
            detail = f"HTTP {status} without an error code"
            raise RegistryError(BAD_REPLY, detail, status=status)
        return data

    def _send(
        self, method: str, path: str, body: BaseModel | None, timeout: float
    ) -> tuple[int, bytes]:
        parts = urlsplit(self._base_url)
        # The SSE stream honours the scheme, so registration must too.
        connection_class = (
            http.client.HTTPSConnection
            if parts.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_class(
            parts.hostname or "127.0.0.1", parts.port, timeout=timeout
        )
        payload = body.model_dump_json().encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        try:
            connection.request(
                method, f"{parts.path.rstrip('/')}{path}", body=payload, headers=headers
            )
            response = connection.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise RegistryError(
                SERVER_UNREACHABLE,
                f"cannot reach the channel server at {self._base_url} "
                f"({type(exc).__name__})",
            ) from None
        finally:
            connection.close()
