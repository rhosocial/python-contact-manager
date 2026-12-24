"""Shared fixtures.

Two database modes, deliberately separate:

* **offline** — an ``AsyncPostgresBackend`` constructed but never connected, with
  the dialect version pinned.  Enough to render SQL and exercise validation, so
  the isolation contract can be asserted without a database.
* **live** — a real PostgreSQL connection.  Skipped, not failed, when the host is
  unreachable, so the offline suite stays runnable anywhere.
"""

from __future__ import annotations

import os
import socket
from typing import AsyncIterator, Iterator

import pytest
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig

from contact_manager.config import get_db_config
from contact_manager.models import MODELS, ApiToken, ApiTokenScope, Contact, ContactPoint, User

os.environ.setdefault("CONTACT_POOL_MIN", "0")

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
    config = get_db_config()
    if not _reachable(config.host, config.port):
        pytest.skip(f"PostgreSQL at {config.host}:{config.port} is unreachable")
    return config


@pytest.fixture
async def tables(db_config) -> AsyncIterator[AsyncPostgresBackend]:
    """Create every table for one test, then drop them, on a pooled connection.

    Drops before creating, not just after: a table left over from an earlier
    schema would survive ``CREATE TABLE IF NOT EXISTS`` and then break the
    ``user_id`` index.

    Only ever touches ``cm_``-prefixed tables.  The database may be shared with
    another service, and dropping its tables would destroy its data — so a test
    that fails to clean up after itself is a bug worth failing on, and
    :func:`test_drop_order_never_leaves_a_foreign_table_behind` guards the
    invariant.
    """
    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.schema import create_all, drop_all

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
    """Bind an identity for one test: ``with as_user("uuid-or-sub"): ...``.

    The key is text in both identity modes, so a test binds the string it
    expects the ownership predicate to carry — never an integer.
    """
    from contextlib import contextmanager

    from contact_manager.identity import reset_cli_user, set_cli_user

    @contextmanager
    def _bind(user_id: str):
        token = set_cli_user(user_id, "cm_test")
        try:
            yield user_id
        finally:
            reset_cli_user(token)

    return _bind


@pytest.fixture
async def account(tables, as_user):
    """A live user with a full-scope token, *and* that identity bound.

    Yields ``(user, plaintext_token)``.  The binding is what makes
    ``Contact(name=...)`` work: ``UserOwnedMixin`` needs
    ``identity.current_user_id()``, and outside a request or a CLI invocation
    there is nowhere else for it to come from.
    """
    user, token = await User.open_account("pytest", label="fixture")
    with as_user(user.id):
        yield user, token
    await user.close_account()


@pytest.fixture
async def second_account(tables, as_user):
    """A second, unrelated user — the other side of every isolation assertion.

    Also binds its own identity, so a test that wants the *other* side rebinds
    explicitly with ``as_user(...)``.
    """
    user, token = await User.open_account("pytest_other", label="fixture")
    with as_user(user.id):
        yield user, token
    await user.close_account()


__all__ = [
    "ApiToken",
    "ApiTokenScope",
    "Contact",
    "ContactPoint",
    "User",
]
