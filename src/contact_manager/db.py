"""Backend wiring: one connection pool, one connection scope per task.

Two problems this solves.

**``Model.configure()`` is per-class.** Each call constructs a new backend
instance and opens its own connection, so configuring four models yields four
connections and a transaction opened through one model does not cover
statements issued through another — they sit on different sessions and cannot
see each other's uncommitted work.

**A single shared connection is not enough either.** A public server handles
concurrent requests; one connection would interleave them and their transactions
would collide.

The answer is ``AsyncBackendPool``. ``pool.connection()`` acquires a backend for
the current task and publishes it on a ContextVar, and ``Model.backend()``
resolves that ContextVar *before* falling back to ``__backend__``
(``base/base.py:1404-1419``). So inside the context every model — the address
book's and the identity library's alike — resolves to the same connection,
different tasks get different connections, and the whole scope is released on
exit.

Two scopes, used by different callers:

* :func:`request_scope` — for a server request.  It only uses the pool's own
  ContextVar, so two concurrent tasks cannot overwrite each other's binding.
* :func:`connection` — for a one-shot CLI process or a test, where binding the
  class attribute is also what makes models usable *outside* the scope (e.g.
  the ORM's table metadata).  It is not safe for concurrent use.

``Model.__backend__`` is still populated as the fallback for code that runs
outside any pool context.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.connection.pool import AsyncBackendPool, PoolConfig
from rhosocial.activerecord.connection.pool import (
    get_current_async_pool as _current_pool,
)

from .config import get_db_config, get_pool_config
from .models import MODELS


async def create_pool(
    config: PostgresConnectionConfig | None = None,
) -> AsyncBackendPool:
    """Build a connection pool.  Does not touch the models.

    Two jobs used to live here, and mixing them is what leaked connections:
    configuring the models (a *process-wide* binding rather than a per-coroutine
    one) and building the pool.  Only the second belongs here; the models are
    bound per coroutine by :func:`connection`, which is where they are used and
    therefore where they can be released.

    No server-version probe either.  ``AsyncBackendPool`` already calls
    ``introspect_and_adapt`` on every backend it connects
    (``AsyncBackendPool._create_backend``), so a connection that has been
    acquired is already adapted and a probe would open a second connection for
    an answer the pool had already obtained.
    """
    connection_config = config or get_db_config()

    sizing = get_pool_config()
    return await AsyncBackendPool.create(
        PoolConfig(
            min_size=sizing.min_size,
            max_size=sizing.max_size,
            backend_factory=lambda: AsyncPostgresBackend(
                connection_config=connection_config
            ),
        )
    )


def current_pool() -> AsyncBackendPool | None:
    """Return the pool active in this task, if any."""
    return _current_pool()


@asynccontextmanager
async def request_scope(pool: AsyncBackendPool) -> AsyncIterator[AsyncPostgresBackend]:
    """Bind one pooled connection for one request, through the pool's ContextVar.

    This is what a server request uses.  It deliberately does **not** write
    ``Model.__backend__``: that attribute is process-wide, so two concurrent
    requests writing it would race and one could restore a binding that belongs
    to the other.  The pool's own ContextVar is per task and propagates into
    the child tasks a request creates, which is exactly the isolation a
    concurrent server needs.

    Reentrant: a nested scope reuses the outer connection rather than acquiring
    a second one, because the pool's connection ContextVar is already set.
    """
    async with pool.connection() as backend:
        yield backend


@asynccontextmanager
async def connection(pool: AsyncBackendPool) -> AsyncIterator[AsyncPostgresBackend]:
    """Bind one pooled connection to the models for the duration of the block.

    This is the coroutine-scope boundary for a one-shot process (the CLI) and
    for tests, where a model operation has to work even outside the scope:
    ``__backend__`` is the fallback that ``Model.backend()`` uses when no
    ContextVar is set.  A server request uses :func:`request_scope` instead —
    binding a class attribute per request is not safe under concurrency.

    The previous bindings are restored rather than cleared.  A caller that
    configured the models itself before entering would otherwise find them
    unbound on exit, and the next operation would fail with a less obvious
    error than the one that caused it.
    """
    async with pool.connection() as backend:
        previous = [(model, model.__backend__) for model in MODELS]
        for model in MODELS:
            model.__backend__ = backend
        try:
            yield backend
        finally:
            for model, prior in previous:
                model.__backend__ = prior


async def close_pool(pool: AsyncBackendPool | None) -> None:
    """Close the pool, if there is one."""
    if pool is not None and not pool.is_closed:
        await pool.close()


@asynccontextmanager
async def transaction():
    """Run a unit of work in a transaction, joining one that is already open.

    Prefers the pool's ``transaction()``, which already handles reentrancy and
    rollback and is scoped to the current task's connection.  The fallback is
    ``Model.transaction()``, whose manager is instance-level: a nested call on
    a shared backend would commit the enclosing unit's work early and then let
    the outer context commit again.
    """
    pool = current_pool()
    if pool is not None:
        async with pool.transaction():
            yield
        return
    backend = MODELS[0].backend()
    if backend.in_transaction:
        yield
    else:
        async with MODELS[0].transaction():
            yield
