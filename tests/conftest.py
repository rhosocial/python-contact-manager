"""Shared fixtures.

Two database modes, deliberately separate:

* **offline** -- an ``AsyncPostgresBackend`` constructed but never connected,
  with the dialect version pinned.  Enough to render SQL and exercise
  validation, so the isolation contract can be asserted without a database.
* **live** -- a real PostgreSQL connection.  Skipped, not failed, when no
  connection is configured or the host is unreachable, so the offline suite
  stays runnable anywhere.

Identity is the deployment's identity system now.  The live fixture creates the
identity application's schema in the same database (the default identity
connection reuses the contact connection) and hands tests an account factory
that mints real users and access tokens through ``rhosocial-user``.
"""

from __future__ import annotations

import os
import socket
from typing import AsyncIterator, Iterator

import pytest
from rhosocial.activerecord.backend.errors import DatabaseError
from rhosocial.activerecord.backend.impl.postgres.backend import AsyncPostgresBackend
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.user.app.local.bootstrap import ASYNC_MODELS
from rhosocial.user.app.local.migrations import run_migrations_async
from rhosocial.user.schema import drop_all_async

from contact_manager.config import get_db_config
from contact_manager.models import MODELS, Contact, ContactPoint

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
    try:
        config = get_db_config()
    except DatabaseError as exc:
        pytest.skip(str(exc))
    if not _reachable(config.host, config.port):
        pytest.skip(f"PostgreSQL at {config.host}:{config.port} is unreachable")
    return config


@pytest.fixture
async def tables(db_config) -> AsyncIterator[AsyncPostgresBackend]:
    """Create both schemas for one test, then drop them.

    Drops before creating, not just after: a table left over from an earlier
    schema would survive ``CREATE TABLE IF NOT EXISTS`` and then break the
    ``user_id`` index.

    The identity tables belong to the identity application; they are created
    by its migrations and dropped here for the same reason.  Only
    ``cm_``-prefixed domain tables are this service's.
    """
    from contact_manager.db import close_pool, connection, create_pool
    from contact_manager.schema import create_all, drop_all

    pool = await create_pool(db_config)
    try:
        async with connection(pool) as backend:
            for model in ASYNC_MODELS:
                model.__backend__ = backend
            try:
                await drop_all(backend)
                await drop_all_async(backend)
                await create_all(backend)
                await run_migrations_async(backend)
                yield backend
            finally:
                await drop_all(backend)
                await drop_all_async(backend)
                for model in ASYNC_MODELS:
                    model.__backend__ = None
    finally:
        await close_pool(pool)


@pytest.fixture
async def tables_backend(tables) -> AsyncPostgresBackend:
    """The same connection the ``tables`` fixture is using.

    For the handful of assertions that are about the *schema* rather than about
    application behaviour -- whether a foreign key actually cascades, for
    instance -- where going through the model layer cannot reach the thing being
    tested.
    """
    return tables


class Accounts:
    """Mint real identity rows through the bundled identity application."""

    async def open_account(
        self,
        username: str,
        *,
        scopes=None,
        password: str = "account password",
        label: str | None = None,
    ):
        """Create a user with a password and one access token.

        Returns ``(user, plaintext_token)``, the shape the old local user model
        had, so tests keep reading naturally.
        """
        from rhosocial.user.app.local.auth import create_access_token_async
        from rhosocial.user.app.local.profile import create_user_async
        from rhosocial.user.identity.password import set_password_async

        from contact_manager.scopes import SCOPES

        user = await create_user_async(
            username, f"{username}@example.io", display_name=username
        )
        await set_password_async(user, password)
        issued = await create_access_token_async(
            user,
            label or f"{username}-token",
            scopes=SCOPES if scopes is None else scopes,
        )
        return user, issued.raw_token


@pytest.fixture
def accounts() -> Accounts:
    return Accounts()


@pytest.fixture
def as_user():
    """Bind an identity for one test: ``with as_user(3): ...``."""
    from contextlib import contextmanager

    from contact_manager.identity import reset_cli_subject, set_cli_subject

    @contextmanager
    def _bind(user_id: int):
        token = set_cli_subject(str(user_id), "cm_test")
        try:
            yield user_id
        finally:
            reset_cli_subject(token)

    return _bind


@pytest.fixture
async def account(tables, accounts, as_user):
    """A live user with a full-scope token, *and* that identity bound.

    Yields ``(user, plaintext_token)``.  The binding is what makes
    ``Contact(name=...)`` work: ``UserOwnedMixin`` needs
    ``identity.current_subject()``, and outside a request or a CLI invocation
    there is nowhere else for it to come from.
    """
    user, token = await accounts.open_account("pytest", label="fixture")
    with as_user(user.id):
        yield user, token


@pytest.fixture
async def second_account(tables, accounts, as_user):
    """A second, unrelated user -- the other side of every isolation assertion."""
    user, token = await accounts.open_account("pytest_other", label="fixture")
    with as_user(user.id):
        yield user, token
