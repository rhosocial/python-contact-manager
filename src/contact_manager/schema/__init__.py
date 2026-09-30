"""PostgreSQL DDL for every table.

Order matters: foreign keys are declared inline, so a referenced table has to
exist before the one pointing at it.

Everything is ``IF NOT EXISTS``.  There is no migration path: the DDL is the
schema, and a database carrying an older shape is not something this project
upgrades in place.

Every name is imported from :mod:`contact_manager.tables`, so the DDL and the
models cannot drift, and both stay inside the ``cm_`` namespace that keeps this
service's tables disjoint from another service's in a shared database.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..tables import (
    CONTACTS,
    CONTACT_POINTS,
    IX_API_TOKEN_SCOPES_SCOPE,
    IX_API_TOKENS_USER,
    IX_CONTACT_POINTS_CONTACT,
    IX_CONTACT_POINTS_USER,
    IX_CONTACT_POINTS_USER_KIND,
    IX_CONTACTS_USER,
    IX_CONTACTS_USER_DELETED,
    IX_CONTACTS_USER_NAME,
    USERS,
)
from ._column import create_index, drop_table
from .contact_points import create_table_expression as create_contact_points_expression
from .contacts import create_table_expression as create_contacts_expression
from .tokens import (
    SCOPES_TABLE,
    TOKENS_TABLE,
    create_token_scopes_expression,
    create_tokens_expression,
)
from .users import create_table_expression as create_users_expression

if TYPE_CHECKING:
    from rhosocial.activerecord.backend.impl.postgres.backend.async_backend import (
        AsyncPostgresBackend,
    )

#: ``(table name, factory)`` in dependency order.  A referenced table has to
#: exist before the one pointing at it.
TABLE_EXPRESSIONS: tuple[tuple[str, Any], ...] = (
    (USERS, create_users_expression),
    (TOKENS_TABLE, create_tokens_expression),
    (SCOPES_TABLE, create_token_scopes_expression),
    (CONTACTS, create_contacts_expression),
    (CONTACT_POINTS, create_contact_points_expression),
)

#: Indexes are standalone statements — CREATE TABLE rejects inline ones.
#:
#: Every index name is ``cm_``-prefixed because index names are schema-global in
#: PostgreSQL.  Constraint names are table-scoped, which is why the constraints
#: above are left anonymous for the server to name.
#:
#: ``ix_cm_contact_points_user_kind`` carries ``kind`` but not ``value``: a
#: ``%keyword%`` ILIKE cannot use a btree index at all, so indexing the searched
#: column for equality would not help, and adding it would imply a selectivity
#: that does not exist.  See the trigram recipe in ``.claude/rules``.
INDEX_EXPRESSIONS = (
    lambda d: create_index(d, IX_API_TOKENS_USER, TOKENS_TABLE, ["user_id"]),
    lambda d: create_index(d, IX_API_TOKEN_SCOPES_SCOPE, SCOPES_TABLE, ["scope"]),
    lambda d: create_index(d, IX_CONTACTS_USER, CONTACTS, ["user_id"]),
    lambda d: create_index(
        d, IX_CONTACTS_USER_NAME, CONTACTS, ["user_id", "name_normalized"]
    ),
    lambda d: create_index(
        d, IX_CONTACTS_USER_DELETED, CONTACTS, ["user_id", "deleted_at"]
    ),
    lambda d: create_index(
        d, IX_CONTACT_POINTS_USER, CONTACT_POINTS, ["user_id"]
    ),
    lambda d: create_index(
        d, IX_CONTACT_POINTS_CONTACT, CONTACT_POINTS, ["contact_id"]
    ),
    lambda d: create_index(
        d,
        IX_CONTACT_POINTS_USER_KIND,
        CONTACT_POINTS,
        ["user_id", "kind"],
    ),
)

#: Children before parents, so no statement has to rely on ``CASCADE``.
DROP_ORDER = (
    CONTACT_POINTS,
    CONTACTS,
    SCOPES_TABLE,
    TOKENS_TABLE,
    USERS,
)


async def create_all(backend: "AsyncPostgresBackend") -> list[str]:
    """Create every table and index if absent.  Returns the table names."""
    dialect = backend.dialect
    created: list[str] = []
    for name, factory in TABLE_EXPRESSIONS:
        await backend.execute(*factory(dialect).to_sql())
        created.append(name)
    for factory in INDEX_EXPRESSIONS:
        await backend.execute(*factory(dialect).to_sql())
    return created


async def drop_all(backend: "AsyncPostgresBackend") -> None:
    """Drop every table, children before parents.

    Only ever touches ``cm_``-prefixed tables.  The database may be shared with
    another service, and dropping its tables would destroy its data.
    """
    dialect = backend.dialect
    for name in DROP_ORDER:
        await backend.execute(*drop_table(dialect, name).to_sql())


__all__ = ["create_all", "drop_all"]
