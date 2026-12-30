"""HTTP routes for the cw-operator subscription registry (#3979).

Served by the queue-events server (``cw queue-channel serve``) next to
``/sse/operator``:

- ``PUT /operator/subscriptions/{id}``: replace a connection's scope.
- ``GET /operator/subscriptions/{id}``: its scope, parked and stuck rows in
  scope, and overlapping connections.
- ``PUT`` / ``DELETE /operator/subscriptions/{id}/marks``: add or remove one
  advisory mark (idempotent).
- ``GET /operator/presence?client=&lane=&ticket=``: whether any live
  connection would be pushed an event for that ticket.

These routes carry no authentication and are for loopback use, on the same
terms as ``/sse/operator`` (R4): the server binds ``127.0.0.1`` by default,
and a non-loopback ``--host`` exposes parked rows and presence as it already
exposes ``/sse/operator`` events. Peers are only ever named by the first 8
characters of their connection id. Writes are ``PUT``/``DELETE``, which a
browser page cannot send cross-origin without a preflight this server does
not answer.

Every error body is ``{"error": <code>, "detail": <text>}``. No route answers
404 itself, so a 404 means a server that predates these routes. None of them
writes a dev-queue row or the state file (R1). Imported only inside
``cw_queue_events_server.make_app``, so starlette loads at module top here.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import anyio
import yaml
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route

from cw.config import load_clients, load_orchestrator_config
from cw.dev_queue import load_dev_queue
from cw.exceptions import CwError
from cw.models.subscription import (
    MarkRequest,
    PresenceView,
    SubscriptionRequest,
    canonical_ticket,
    short_id,
)
from cw.operator_status import build_status_view
from cw.subscription_matching import is_present
from cw.subscription_registry import NoScopeError, UnknownConnectionError

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import BaseRoute

    from cw.models import ClientConfig
    from cw.models.subscription import StatusView
    from cw.subscription_registry import Connection, SubscriptionRegistry

logger = logging.getLogger(__name__)

_BAD_REQUEST = 400
_CONFLICT = 409
_UNPROCESSABLE = 422
_UNAVAILABLE = 503

INVALID_REQUEST = "invalid_request"
UNKNOWN_CONNECTION = "unknown_connection"
UNKNOWN_CLIENT = "unknown_client"
UNKNOWN_LANE = "unknown_lane"
NO_SCOPE = "no_scope"
CONFIG_UNAVAILABLE = "config_unavailable"
STATE_UNAVAILABLE = "state_unavailable"

# What a clients.yaml or dev-queue read can raise: a cw refusal, an I/O
# error, a pydantic ValidationError (a ValueError) or a raw YAML error.
_READ_ERRORS = (CwError, OSError, ValueError, yaml.YAMLError)


def _error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


def _describe_validation(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or 'body'}: {err['msg']}"
        for err in exc.errors()
    )


async def _parse[ModelT: BaseModel](
    request: Request, model: type[ModelT]
) -> tuple[ModelT | None, str]:
    """``(body, "")``, or ``(None, detail)`` for a body that does not validate."""
    raw = await request.body()
    try:
        return model.model_validate_json(raw), ""
    except ValidationError as exc:
        return None, _describe_validation(exc)


def _unknown_connection(connection_id: str) -> JSONResponse:
    # Expected while a proxy reconnects: its PUT can race the new SSE connect.
    logger.debug("cw-operator: unknown connection %s", short_id(connection_id))
    return _error(
        _CONFLICT,
        UNKNOWN_CONNECTION,
        "no live cw-operator connection has this id",
    )


def _lane_error(body: SubscriptionRequest, config: ClientConfig) -> str | None:
    unknown = sorted(set(body.lanes) - config.lane_names)
    if not unknown:
        return None
    return (
        f"client {body.client!r} has no lane {', '.join(unknown)}; "
        f"its lanes are {', '.join(sorted(config.lane_names))}"
    )


class _Handlers:
    """The route handlers, bound to one registry."""

    def __init__(self, registry: SubscriptionRegistry) -> None:
        self._registry = registry

    def _reject(
        self,
        connection_id: str,
        client: str | None,
        status: int,
        code: str,
        detail: str,
    ) -> JSONResponse:
        """A refused scope PUT: the old scope stays, the held records are released."""
        try:
            self._registry.mark_registered(connection_id)
        except UnknownConnectionError:
            return _unknown_connection(connection_id)
        logger.warning(
            "cw-operator: scope rejected for %s (client %r): %s: %s",
            short_id(connection_id),
            client,
            code,
            detail,
        )
        return _error(status, code, detail)

    async def subscription(self, request: Request) -> Response:
        connection_id: str = request.path_params["connection_id"]
        if request.method == "GET":
            return await self._status(connection_id)
        return await self._put_scope(request, connection_id)

    async def _put_scope(self, request: Request, connection_id: str) -> Response:
        if self._registry.get(connection_id) is None:
            return _unknown_connection(connection_id)
        body, detail = await _parse(request, SubscriptionRequest)
        if body is None:
            return self._reject(
                connection_id, None, _BAD_REQUEST, INVALID_REQUEST, detail
            )
        if body.client is not None:
            refused = await self._check_client(connection_id, body)
            if refused is not None:
                return refused
        try:
            connection = self._registry.replace_scope(
                connection_id,
                client=body.client,
                lanes=body.lanes,
                tickets=body.tickets,
            )
        except UnknownConnectionError:
            return _unknown_connection(connection_id)
        logger.info(
            "cw-operator: scope accepted for %s (client %r, %d lane(s), %d ticket(s))",
            connection.short_id,
            connection.client,
            len(connection.lanes),
            len(connection.tickets),
        )
        return JSONResponse(connection.view().model_dump(mode="json"))

    async def _check_client(
        self, connection_id: str, body: SubscriptionRequest
    ) -> JSONResponse | None:
        try:
            clients = await anyio.to_thread.run_sync(load_clients)
        except _READ_ERRORS:
            logger.warning(
                "cw-operator: %s: cannot read clients.yaml for %s",
                CONFIG_UNAVAILABLE,
                short_id(connection_id),
                exc_info=True,
            )
            return self._reject(
                connection_id,
                body.client,
                _UNAVAILABLE,
                CONFIG_UNAVAILABLE,
                "could not read clients.yaml; see the channel server log",
            )
        config = clients.get(body.client or "")
        if config is None:
            return self._reject(
                connection_id,
                body.client,
                _UNPROCESSABLE,
                UNKNOWN_CLIENT,
                f"no configured cw client {body.client!r}",
            )
        lane_detail = _lane_error(body, config)
        if lane_detail is not None:
            return self._reject(
                connection_id, body.client, _UNPROCESSABLE, UNKNOWN_LANE, lane_detail
            )
        return None

    async def _status(self, connection_id: str) -> Response:
        connection = self._registry.get(connection_id)
        if connection is None or not connection.registered:
            return _unknown_connection(connection_id)
        try:
            view = await anyio.to_thread.run_sync(self._build_status, connection)
        except _READ_ERRORS:
            logger.warning(
                "cw-operator: %s: cannot read the dev queue or cw config for %s",
                STATE_UNAVAILABLE,
                connection.short_id,
                exc_info=True,
            )
            return _error(
                _UNAVAILABLE,
                STATE_UNAVAILABLE,
                "could not read the dev queue or cw config; see the channel server log",
            )
        return JSONResponse(view.model_dump(mode="json"))

    def _build_status(self, connection: Connection) -> StatusView:
        # The stuck-row scan swallows a config it cannot read and drops the
        # rows, so load both here to let the failure reach the caller.
        load_clients()
        load_orchestrator_config(create=False)
        return build_status_view(
            connection,
            self._registry.snapshot(),
            load_dev_queue(),
            now=datetime.now(UTC),
        )

    async def marks(self, request: Request) -> Response:
        connection_id: str = request.path_params["connection_id"]
        if self._registry.get(connection_id) is None:
            return _unknown_connection(connection_id)
        body, detail = await _parse(request, MarkRequest)
        if body is None:
            return _error(_BAD_REQUEST, INVALID_REQUEST, detail)
        adding = request.method == "PUT"
        change = self._registry.add_mark if adding else self._registry.remove_mark
        try:
            connection = change(connection_id, ticket=body.ticket, pr=body.pr)
        except NoScopeError as exc:
            return _error(_UNPROCESSABLE, NO_SCOPE, exc.args[0])
        except UnknownConnectionError:
            return _unknown_connection(connection_id)
        logger.info(
            "cw-operator: %s %s for %s (client %r)",
            "mark" if adding else "unmark",
            f"ticket {body.ticket}" if body.ticket is not None else f"pr {body.pr}",
            connection.short_id,
            connection.client,
        )
        marks = connection.view().marks
        return JSONResponse({"marks": [m.model_dump(mode="json") for m in marks]})

    async def presence(self, request: Request) -> Response:
        params = request.query_params
        client = params.get("client", "").strip()
        lane = params.get("lane", "").strip()
        ticket = canonical_ticket(params.get("ticket", ""))
        if not (client and lane and ticket):
            return _error(
                _BAD_REQUEST,
                INVALID_REQUEST,
                "client, lane and ticket are all required and must not be blank",
            )
        present = is_present(
            self._registry.snapshot(), client=client, lane=lane, ticket=ticket
        )
        return JSONResponse(PresenceView(present=present).model_dump(mode="json"))


def build_subscription_routes(registry: SubscriptionRegistry) -> list[BaseRoute]:
    """The ``/operator/...`` routes over *registry*; append after the SSE mounts."""
    handlers = _Handlers(registry)
    routes: list[Any] = [
        Route(
            "/operator/subscriptions/{connection_id}",
            handlers.subscription,
            methods=["GET", "PUT"],
        ),
        Route(
            "/operator/subscriptions/{connection_id}/marks",
            handlers.marks,
            methods=["PUT", "DELETE"],
        ),
        Route("/operator/presence", handlers.presence, methods=["GET"]),
    ]
    return routes
