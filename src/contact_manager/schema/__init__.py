# src/contact_manager/schema/__init__.py
"""The contact-manager schema, ordered.

The statements themselves are defined once, in
:mod:`contact_manager.schema.queries`, as the named queries the backend CLI
executes.  What lives here is the order they have to be applied in: a foreign
key is declared inline, so a referenced table has to exist first, and drops go
the other way so no statement relies on ``CASCADE``.

Every name comes from :mod:`contact_manager.tables`, so the DDL and the models
cannot drift, and both stay inside the ``cm_`` namespace that keeps this
service's tables disjoint from another service's in a shared database.

``create_all`` / ``drop_all`` are the programmatic form of the same named
queries, for tests and CI.  The server does not call them: provisioning is the
released deploy step (``contact-manager-setup-db``), so a running process never
writes DDL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rhosocial.activerecord.backend.named_expression import resolve_named_expression
from rhosocial.activerecord.backend.options import ExecutionOptions
from rhosocial.activerecord.backend.schema import StatementType

from ..tables import API_TOKEN_SCOPES, API_TOKENS, CONTACT_POINTS, CONTACTS, USERS
from .queries import (
    create_contact_points_contact_index,
    create_contact_points_table,
    create_contact_points_user_index,
    create_contact_points_user_kind_index,
    create_contacts_table,
    create_contacts_user_deleted_index,
    create_contacts_user_index,
    create_contacts_user_name_index,
    create_token_scopes_scope_index,
    create_token_scopes_table,
    create_tokens_table,
    create_tokens_user_index,
    create_users_table,
    drop_contact_points_table,
    drop_contacts_table,
    drop_token_scopes_table,
    drop_tokens_table,
    drop_users_table,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rhosocial.activerecord.backend.impl.postgres.backend import (
        AsyncPostgresBackend,
    )


class NamedQuery:
    """How the resolver, the CLI and the tests address one named query."""

    @staticmethod
    def qualified(function: Any) -> str:
        """The dotted name of *function*, as the CLI would be given it."""
        return f"{function.__module__}.{function.__qualname__}"

    @staticmethod
    async def apply(backend: "AsyncPostgresBackend", function: Any) -> None:
        """Resolve the query against the backend's dialect and execute it."""
        statement = resolve_named_expression(
            NamedQuery.qualified(function), backend.dialect
        )
        await backend.execute(
            *statement.to_sql(),
            options=ExecutionOptions(stmt_type=StatementType.DDL),
        )


#: ``(table name, named query)`` in dependency order.  A referenced table has to
#: exist before the one pointing at it.
TABLE_EXPRESSIONS: tuple[tuple[str, Any], ...] = (
    (USERS, create_users_table),
    (API_TOKENS, create_tokens_table),
    (API_TOKEN_SCOPES, create_token_scopes_table),
    (CONTACTS, create_contacts_table),
    (CONTACT_POINTS, create_contact_points_table),
)

#: Indexes are standalone statements: PostgreSQL's planner suggests the split
#: ``CREATE TABLE`` / ``CREATE INDEX`` layout, and the statement refuses an
#: inline index on that layout.
INDEX_EXPRESSIONS = (
    create_tokens_user_index,
    create_token_scopes_scope_index,
    create_contacts_user_index,
    create_contacts_user_name_index,
    create_contacts_user_deleted_index,
    create_contact_points_user_index,
    create_contact_points_contact_index,
    create_contact_points_user_kind_index,
)

#: Children before parents, so no statement has to rely on ``CASCADE``.
DROP_ORDER = (
    CONTACT_POINTS,
    CONTACTS,
    API_TOKEN_SCOPES,
    API_TOKENS,
    USERS,
)

#: ``(table name, named query)`` in :data:`DROP_ORDER` order.
DROP_EXPRESSIONS: tuple[tuple[str, Any], ...] = (
    (CONTACT_POINTS, drop_contact_points_table),
    (CONTACTS, drop_contacts_table),
    (API_TOKEN_SCOPES, drop_token_scopes_table),
    (API_TOKENS, drop_tokens_table),
    (USERS, drop_users_table),
)


async def create_all(backend: "AsyncPostgresBackend") -> list[str]:
    """Create every table and index if absent.  Returns the table names."""
    created: list[str] = []
    for name, factory in TABLE_EXPRESSIONS:
        await NamedQuery.apply(backend, factory)
        created.append(name)
    for factory in INDEX_EXPRESSIONS:
        await NamedQuery.apply(backend, factory)
    return created


async def drop_all(backend: "AsyncPostgresBackend") -> None:
    """Drop every table, children before parents.

    Only ever touches ``cm_``-prefixed tables.  The database may be shared with
    another service, and dropping its tables would destroy its data.
    """
    for _name, factory in DROP_EXPRESSIONS:
        await NamedQuery.apply(backend, factory)


__all__ = ["create_all", "drop_all"]
