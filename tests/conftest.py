"""Shared fixtures.

Four database modes, deliberately separate:

* **dialect only** — an ``AsyncPostgresBackend`` constructed but never connected,
  with the dialect version pinned.  Enough to render SQL and DDL, so the isolation
  and schema contracts can be asserted without a server.
* **offline identity** — an in-memory SQLite database carrying the library's
  identity tables.  Sign-in, sessions and local tokens are real code paths, run
  without PostgreSQL and without the network.
* **live** — a real PostgreSQL connection.  Skipped, not failed, when the host
  is unreachable, so the offline suite stays runnable anywhere.
* **ASGI** — the composed application driven in-process, with the lifespan run
  and the process pool replaced by the offline one.
"""

from __future__ import annotations

import asyncio
import os
import socket
from contextlib import asynccontextmanager
from typing import AsyncIterator, Iterator

import pytest
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig

from contact_manager.config import get_db_config
from contact_manager.models import MODELS

# A deployment value, and a test-only one: the surface needs a session secret,
# and a guard would rightly refuse a default compiled into `src/`.
os.environ.setdefault(
    "RHOSOCIAL_CONTACT_WEB_SESSION_SECRET", "offline-test-session-secret"
)
# `apply_cli_defaults` writes the same name; a CLI process wants no warmup.
os.environ.setdefault("RHOSOCIAL_CONTACT_POOL_MIN", "0")

FAKE_CONNECTION = PostgresConnectionConfig(
    host="127.0.0.1", port=1, database="offline", username="offline", password="offline"
)


@pytest.fixture
def offline_backend() -> Iterator[AsyncPostgresBackend]:
    """A dialect-only backend, attached for the duration of one test."""
    backend = AsyncPostgresBackend(connection_config=FAKE_CONNECTION)
    backend.dialect._version = (18, 0, 0)
    saved = {model: model.__backend__ for model in MODELS}
    for model in MODELS:
        model.__backend__ = backend
    try:
        yield backend
    finally:
        for model, previous in saved.items():
            model.__backend__ = previous


def _reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def db_config() -> PostgresConnectionConfig:
    from rhosocial.activerecord.backend.errors import DatabaseError

    try:
        config = get_db_config()
    except DatabaseError as exc:
        pytest.skip(f"no database configuration: {exc}")
    if not _reachable(config.host, config.port):
        pytest.skip(f"PostgreSQL at {config.host}:{config.port} is unreachable")
    return config


@pytest.fixture
async def tables(db_config) -> AsyncIterator[AsyncPostgresBackend]:
    """Create every table for one test, then drop them, on a pooled connection.

    Drops before creating, not just after: a table left over from an earlier
    schema would survive ``CREATE TABLE IF NOT EXISTS`` and then break the
    ``user_id`` index.

    Only ever touches this deployment's schema and its own table names.  The
    database may be shared with another service, and dropping its tables would
    destroy its data.
    """
    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.models.impl.postgres import create_all, drop_all

    pool = await create_pool(db_config)
    try:
        async with connection(pool) as backend:
            await drop_all(backend)
            await create_all(backend)
            try:
                yield backend
            finally:
                await drop_all(backend)
    finally:
        await close_pool(pool)


@pytest.fixture
async def tables_backend(tables) -> AsyncPostgresBackend:
    """The same connection the ``tables`` fixture is using.

    For the handful of assertions that are about the *schema* rather than about
    application behaviour — whether a foreign key actually cascades, for
    instance — where going through the model layer cannot reach the thing being
    tested.
    """
    return tables


@pytest.fixture
def as_user():
    """Bind an identity for one test: ``with as_user("42"): ...``.

    The key is text in both identity modes, so a test binds the string it
    expects the ownership predicate to carry — never an integer.
    """
    from contextlib import contextmanager

    from contact_manager.identity import reset_cli_user, set_cli_user

    @contextmanager
    def _bind(user_id: str | int):
        token = set_cli_user(user_id, "test-token")
        try:
            yield str(user_id)
        finally:
            reset_cli_user(token)

    return _bind


@pytest.fixture
async def account(tables, as_user):
    """A live local account with a full-scope token, *and* that identity bound.

    Built through the identity library, not through a bespoke helper: the
    account row, its profile, its password credential and its token are the
    library's tables, and the token is the same object the MCP path verifies.

    Yields ``(user, plaintext_token)``.  The binding is what makes
    ``Contact(name=...)`` work: ``UserOwnedMixin`` needs
    ``identity.current_user_id()``, and outside a request there is nowhere else
    for it to come from.
    """
    from rhosocial.user.models.identity.password import set_password_async
    from rhosocial.user.models.identity.profile import create_user_async
    from rhosocial.user.models.identity.token import AsyncLocalTokenIssuer

    from contact_manager.scopes import SCOPES

    user = await create_user_async("pytest", "pytest@example.test")
    await set_password_async(user, "pytest-password")
    issued = await AsyncLocalTokenIssuer.issue(user.id, SCOPES)
    with as_user(user.id):
        yield user, issued.token


@pytest.fixture
async def second_account(tables, as_user):
    """A second, unrelated user — the other side of every isolation assertion.

    Also binds its own identity, so a test that wants the *other* side rebinds
    explicitly with ``as_user(...)``.
    """
    from rhosocial.user.models.identity.password import set_password_async
    from rhosocial.user.models.identity.profile import create_user_async
    from rhosocial.user.models.identity.token import AsyncLocalTokenIssuer

    from contact_manager.scopes import SCOPES

    user = await create_user_async("pytest_other", "pytest_other@example.test")
    await set_password_async(user, "pytest-password")
    issued = await AsyncLocalTokenIssuer.issue(user.id, SCOPES)
    with as_user(user.id):
        yield user, issued.token



# ── Offline identity ─────────────────────────────────────────────────────────


class OfflinePool:
    """A pool stand-in over the one in-memory SQLite connection.

    Implements what ``db.request_scope`` and ``db.connection`` use
    (``connection()`` and ``is_closed``), so the HTTP path, the token verifier
    and the CLI's one-shot scope all run unchanged — only the driver differs
    from a deployment.
    """

    def __init__(self, backend) -> None:
        self._backend = backend
        self.is_closed = False

    @asynccontextmanager
    async def connection(self, timeout=None):
        yield self._backend

    async def close(self) -> None:
        """Mark the stand-in closed; the fixture owns the real connection."""
        self.is_closed = True


@pytest.fixture
async def offline_identity() -> AsyncIterator[OfflinePool]:
    """An in-memory account store, with every model bound to it.

    Only the library's identity tables are created: the address book's DDL is
    PostgreSQL-specific (JSONB, SERIAL), and the identity paths under test
    never touch it.
    """
    try:
        from rhosocial.activerecord.backend.impl.sqlite.backend import (
            AsyncSQLiteBackend,
        )
        from rhosocial.activerecord.backend.impl.sqlite.config import (
            SQLiteConnectionConfig,
        )
    except ImportError:  # pragma: no cover - the test extra installs aiosqlite
        pytest.skip("aiosqlite is not installed")

    from rhosocial.user.models.identity.models import AsyncUser
    from rhosocial.user.models.identity.password import PasswordAuth
    from rhosocial.user.models.identity.profile import UserInfo
    from rhosocial.user.models.identity.token import LocalToken
    from rhosocial.user.models.impl.postgres.schema import create_all_async

    backend = AsyncSQLiteBackend(connection_config=SQLiteConnectionConfig(database=":memory:"))
    await backend.connect()
    saved = {model: model.__backend__ for model in MODELS}
    for model in MODELS:
        model.__backend__ = backend
    try:
        await create_all_async(
            backend, sources=[AsyncUser, UserInfo, PasswordAuth, LocalToken]
        )
        yield OfflinePool(backend)
    finally:
        await backend.disconnect()
        for model, previous in saved.items():
            model.__backend__ = previous


# ── Running the composed ASGI app ───────────────────────────────────────────


@asynccontextmanager
async def running_app(app) -> AsyncIterator[None]:
    """Run an ASGI application's lifespan for the duration of a block.

    The MCP transport's session manager only answers a request after its
    lifespan has started (``StreamableHTTPSessionManager._handle_request``
    refuses without a task group), and uvicorn is the thing that normally
    drives it.  Driving it here lets the composed application be exercised
    in-process, without a server and without a network.
    """
    out: list[dict] = []
    started = asyncio.Event()
    shutdown_requested = asyncio.Event()
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "lifespan.startup"}
        await shutdown_requested.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message):
        out.append(message)
        if message["type"].startswith("lifespan.startup"):
            started.set()

    scope = {
        "type": "lifespan",
        "asgi": {"version": "3.0", "spec_version": "2.0"},
        "app": app,
        "state": {},
    }
    task = asyncio.create_task(app(scope, receive, send))
    await started.wait()
    assert out and out[0]["type"] == "lifespan.startup.complete", out
    try:
        yield
    finally:
        shutdown_requested.set()
        await task


@pytest.fixture
def run_app():
    """``async with run_app(app): ...`` — drives the app's lifespan."""
    return running_app


__all__ = [
    "MODELS",
    "OfflinePool",
    "run_app",
]
