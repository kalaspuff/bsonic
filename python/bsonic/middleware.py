"""Middleware: code that runs around every operation of a client.

Middleware sees each operation as a :class:`Request` (which operation, on which database,
collection and model) and returns its :class:`Response` (the result and its
:class:`~bsonic.OperationRecord`)::

    async def tenant_guard(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        if request.database is not None and request.database != current_tenant_database():
            raise PermissionError(f"{request.operation} on {request.database}")
        return await call_next(request)


    client.use(tenant_guard)

Typical uses: access control and tenant isolation, auditing, timing, fault injection in
staging. Middleware runs for each command an operation sends to the server: the first batch of
a query (``find``) and each further one (``get_more``), each write, each commit.

A request names the operation's target, never its documents, filters or updates: middleware can
refuse an operation, run it again, time it or note what it did, but not change what it sends
(values are checked by the layers that build them, which middleware must not get around).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from bsonic.results import OperationRecord  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.session import Session  # noqa: TC001 - typing.get_type_hints() reads it (#533)

__all__ = ["CallNext", "Middleware", "Request", "Response"]


@dataclass(frozen=True, eq=False)
class Request:
    """One operation, as middleware sees it.

    Attributes:
        operation: bsonic's name of the operation (``"insert_one"``, ``"find"``, ``"get_more"``,
            ``"commit_transaction"``, ...).
        command: The MongoDB command it sends (``"insert"``, ``"find"``, ``"getMore"``).
        database: The database, when the operation has one.
        collection: The collection, when the operation has one.
        model: The model class, when a repository runs the operation.
        session: The session it runs in, if any.
        context: Data the middleware of this operation share (the only part they may change).
    """

    operation: str
    command: str
    database: str | None
    collection: str | None
    model: type | None = None
    session: Session | None = None
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, eq=False)
class Response:
    """The outcome of an operation that succeeded.

    Attributes:
        output: What the operation returned (the native result, before the method that called it
            builds its own result). It holds documents, so the response's ``repr()`` leaves it out.
        record: What it did: its duration, attempts, documents and bytes.
    """

    output: Any = field(repr=False)
    record: OperationRecord


#: What a middleware awaits to run the operation (and the middleware after it): takes the request,
#: returns the response.
type CallNext = Callable[[Request], Awaitable[Response]]
#: An async function around every operation of a client (``client.use(middleware)``): it gets the
#: request and the next step, and returns the response, or raises to refuse the operation.
type Middleware = Callable[[Request, CallNext], Awaitable[Response]]
