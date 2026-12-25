# src/contact_manager/schema/__init__.py
"""The contact-manager schema, ordered: identity tables first, then the address book.

The statements come from two definitions that must not be duplicated:

* ``rhosocial.user.ddl.queries`` — ``users``, ``user_infos``,
  ``password_auths`` and ``local_tokens``.  The identity library owns their
  names, their columns and their foreign keys, so this project applies the
  library's named queries with its deployment schema instead of writing a
  second copy.
* :mod:`contact_manager.schema.queries` — ``cm_contacts`` and
  ``cm_contact_points``.  This service owns those.

What lives here is the *order*: a foreign key is declared inline, so a
referenced table has to exist first, and drops go the other way so no statement
relies on ``CASCADE``.

``create_all`` / ``drop_all`` are the programmatic form of the same statements,
for tests and CI.  The server does not call them: provisioning is the released
deploy step (``contact-manager-setup-db``), so a running process never writes
DDL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from rhosocial.activerecord.backend.named_expression import resolve_named_expression
from rhosocial.activerecord.backend.options import ExecutionOptions
from rhosocial.activerecord.backend.schema import StatementType
from rhosocial.user.ddl.queries import NamedStatements

# Registration is by import: these are the library's optional modules, and the
# tables only exist once their module has been imported.
from rhosocial.user.identity import password as _password  # noqa: F401
from rhosocial.user.identity import profile as _profile  # noqa: F401
from rhosocial.user.identity import token as _local_token  # noqa: F401

from ..config import get_schema_name
from ..tables import CONTACT_POINTS, CONTACTS
from .queries import (
    create_contact_points_contact_index,
    create_contact_points_table,
    create_contact_points_user_index,
    create_contact_points_user_kind_index,
    create_contacts_table,
    create_contacts_user_deleted_index,
    create_contacts_user_index,
    create_contacts_user_name_index,
    create_schema_statement,
    drop_contact_points_table,
    drop_contacts_table,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase
    from rhosocial.activerecord.backend.impl.postgres.backend import (
        AsyncPostgresBackend,
    )


class SchemaStatements:
    """Resolve the whole schema on one dialect, with one deployment schema.

    ``schema`` is the deployment's schema name (``RHOSOCIAL_CONTACT_DB_SCHEMA``).
    Naming one qualifies every table and every foreign key, and prepends
    ``CREATE SCHEMA IF NOT EXISTS`` so a fresh database can take a qualified
    first statement.  ``None`` renders the unqualified shape a single-schema
    development database uses.

    The library tables are resolved through ``NamedStatements.create_steps`` —
    the same function the library's own migration uses — so an in-process
    caller and the backend CLI cannot apply different DDL.
    """

    #: Identity tables in creation order (parents first).
    LIBRARY_TABLES: tuple[str, ...] = (
        "users",
        "user_infos",
        "password_auths",
        "local_tokens",
    )

    #: Address-book tables in creation order.
    APP_TABLES = (
        (CONTACTS, create_contacts_table),
        (CONTACT_POINTS, create_contact_points_table),
    )

    #: Address-book indexes, after their tables.
    APP_INDEXES = (
        create_contacts_user_index,
        create_contacts_user_name_index,
        create_contacts_user_deleted_index,
        create_contact_points_user_index,
        create_contact_points_contact_index,
        create_contact_points_user_kind_index,
    )

    def __init__(self, dialect: "SQLDialectBase", schema: Optional[str] = None) -> None:
        self._dialect = dialect
        self._schema = schema or None

    @property
    def schema(self) -> Optional[str]:
        return self._schema

    def create(self) -> list[Any]:
        """Every CREATE statement, in dependency order."""
        statements: list[Any] = []
        if self._schema:
            statements.append(
                create_schema_statement(self._dialect, self._schema)
            )
        for table in self.LIBRARY_TABLES:
            statements.extend(self._library(table))
        for _name, factory in self.APP_TABLES:
            statements.append(factory(self._dialect, self._schema))
        for factory in self.APP_INDEXES:
            statements.append(factory(self._dialect, self._schema))
        return statements

    def drop(self) -> list[Any]:
        """Every DROP statement, children before parents.

        The schema itself is never dropped: it may hold another application's
        tables, and a provisioning step that removes it would destroy them.
        """
        statements: list[Any] = [
            drop_contact_points_table(self._dialect, self._schema),
            drop_contacts_table(self._dialect, self._schema),
        ]
        for table in reversed(self.LIBRARY_TABLES):
            statements.extend(self._library_drop(table))
        return statements

    def _library(self, table: str) -> list[Any]:
        steps = NamedStatements.create_steps(table, self._dialect, schema=self._schema)
        return [resolve_named_expression(path, self._dialect, params) for path, params in steps]

    def _library_drop(self, table: str) -> list[Any]:
        steps = NamedStatements.drop_steps(table, schema=self._schema)
        return [resolve_named_expression(path, self._dialect, params) for path, params in steps]


#: ``(table name, named query)`` for the address book, kept as a named export so
#: the offline tests can render one table without rebuilding the whole plan.
TABLE_EXPRESSIONS: tuple[tuple[str, Any], ...] = tuple(
    (name, factory) for name, factory in SchemaStatements.APP_TABLES
)

#: The address-book indexes, in order.
INDEX_EXPRESSIONS = SchemaStatements.APP_INDEXES

#: Children before parents, for the address book alone.
DROP_ORDER = (CONTACT_POINTS, CONTACTS)


class SchemaApplier:
    """Execute a :class:`SchemaStatements` plan on a backend."""

    def __init__(self, backend: "AsyncPostgresBackend") -> None:
        self._backend = backend

    async def create(self) -> list[str]:
        """Create every schema object.  Returns the table names."""
        plan = SchemaStatements(self._backend.dialect, get_schema_name() or None)
        options = ExecutionOptions(stmt_type=StatementType.DDL)
        names = list(schema_objects(plan))
        for statement in plan.create():
            sql, params = statement.to_sql()
            await self._backend.execute(sql, params, options=options)
        return names

    async def drop(self) -> None:
        """Drop this service's tables, children before parents."""
        plan = SchemaStatements(self._backend.dialect, get_schema_name() or None)
        options = ExecutionOptions(stmt_type=StatementType.DDL)
        for statement in plan.drop():
            sql, params = statement.to_sql()
            await self._backend.execute(sql, params, options=options)


def schema_objects(plan: SchemaStatements) -> tuple[str, ...]:
    """The table names one plan creates, for a report."""
    return SchemaStatements.LIBRARY_TABLES + tuple(
        name for name, _factory in SchemaStatements.APP_TABLES
    )


async def create_all(backend: "AsyncPostgresBackend") -> list[str]:
    """Create every table and index if absent.  Returns the table names."""
    return await SchemaApplier(backend).create()


async def drop_all(backend: "AsyncPostgresBackend") -> None:
    """Drop every table this plan owns, children before parents.

    Only ever touches this application's schema and its two prefixes: the
    database may be shared with another service, and dropping its tables would
    destroy its data.
    """
    await SchemaApplier(backend).drop()


__all__ = [
    "DROP_ORDER",
    "INDEX_EXPRESSIONS",
    "SchemaApplier",
    "SchemaStatements",
    "TABLE_EXPRESSIONS",
    "create_all",
    "drop_all",
    "schema_objects",
]
