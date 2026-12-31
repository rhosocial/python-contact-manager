# src/contact_manager/models/impl/postgres/schema.py
"""The PostgreSQL DDL for the address book: statements, plan, and their order.

``rhosocial-activerecord`` derives no DDL from a model unless the model declares
storage, so this application declares it here — beside the models it belongs to,
because PostgreSQL's storage types and constraint clauses are a property of the
database, not of the Python side.

Every statement is one plain function that takes the PostgreSQL dialect and,
optionally, the schema to qualify, and returns the typed DDL statement built on
that dialect, so it is executable by name through the backend CLI::

    python -m rhosocial.activerecord.backend.impl.postgres named-expression \
        contact_manager.models.impl.postgres.schema.create_contacts_table \
        --db-file … --param schema=cm

These functions are the only place the address-book schema is written down.
:class:`SchemaStatements` orders them (identity tables first, then the address
book), :mod:`contact_manager.models.impl.postgres.migration` hands that plan to
the backend CLI, and the offline tests render the same objects, so a column
cannot be added here and missing from one of the other two.

The identity tables are **not** here.  ``users``, ``user_infos``,
``password_auths`` and ``local_tokens`` are ``rhosocial.user``'s declarations,
applied through that library's named queries with the same ``schema`` — one
definition, owned by the library that also owns the models.  The three imports
below are registration, not a declaration: the library's optional identity
modules have to be imported before its named queries can be resolved.

The rest of ``rhosocial.user.models.impl.postgres.schema`` (:class:`NamedStatements`) is used by
:class:`SchemaStatements` the same way — one definition, no second copy.

Everything is ``IF NOT EXISTS``.  There is no migration path: the DDL is the
schema, and a database carrying an older shape is not something this project
upgrades in place.

**The row owner is text, in one column type, in both identity modes**
(``cm_contacts.user_id`` / ``cm_contact_points.user_id``).  A deployment that
changes identity mode does not change the schema, and the ownership predicate
stays one shape.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from rhosocial.activerecord.backend.expression import (
    ColumnConstraint,
    ColumnDefaultConstraint,
    ColumnDefinition,
    ColumnForeignKeyConstraint,
    ColumnNotNullConstraint,
    ColumnPrimaryKeyConstraint,
    ColumnUniqueConstraint,
    CreateIndexStatement,
    CreateSchemaStatement,
    CreateTableStatement,
    DropTableStatement,
)
from rhosocial.activerecord.backend.expression.objects import Index, Schema, Table
from rhosocial.activerecord.backend.expression.statements import ReferentialAction
from rhosocial.activerecord.backend.expression.types import (
    BooleanType,
    DateType,
    IntegerType,
    JsonBType,
    TextType,
    TimestampTzType,
    VarCharType,
)
from rhosocial.activerecord.backend.impl.postgres.expression.types import (
    PostgresSerialType,
)
from rhosocial.activerecord.backend.named_expression import resolve_named_expression
from rhosocial.activerecord.backend.options import ExecutionOptions
from rhosocial.activerecord.backend.schema import StatementType
from rhosocial.user.models.impl.postgres.schema import NamedStatements

# Registration is by import: these are the library's optional modules, and the
# tables only exist once their module has been imported.
from rhosocial.user.models.identity import password as _password  # noqa: F401
from rhosocial.user.models.identity import profile as _profile  # noqa: F401
from rhosocial.user.models.identity import token as _local_token  # noqa: F401

from ....config import get_schema_name
from ....tables import (
    CONTACT_POINTS,
    CONTACTS,
    IX_CONTACT_POINTS_CONTACT,
    IX_CONTACT_POINTS_USER,
    IX_CONTACT_POINTS_USER_KIND,
    IX_CONTACTS_USER,
    IX_CONTACTS_USER_DELETED,
    IX_CONTACTS_USER_NAME,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase
    from rhosocial.activerecord.backend.expression.types import DataType
    from rhosocial.activerecord.backend.impl.postgres.backend import (
        AsyncPostgresBackend,
    )


class ColumnClauses:
    """Builders for the clauses one column definition is assembled from."""

    @staticmethod
    def definition(
        dialect: "SQLDialectBase",
        name: str,
        data_type: "DataType",
        *,
        primary_key: bool = False,
        not_null: bool = False,
        unique: bool = False,
        default: Any | None = None,
        references: Optional[tuple[str, str]] = None,
        on_delete: Optional[ReferentialAction] = None,
        schema: Optional[str] = None,
    ) -> ColumnDefinition:
        """Build one ``ColumnDefinition``.

        ``references`` is ``(table, column)``; combined with ``schema`` and
        ``on_delete`` it emits a column-level ``FOREIGN KEY`` that names the
        referenced table in the same schema as the referencing one.

        The constraints are emitted *anonymous*, so PostgreSQL names them after
        the table and column and they stay unique across a database that hosts
        another service's tables.  Nothing here may rely on a constraint name;
        a name that has to be unique belongs in ``table_constraints`` with a
        name derived from the table.
        """
        constraints: list[ColumnConstraint] = []
        if primary_key:
            constraints.append(
                ColumnConstraint(dialect, branch=ColumnPrimaryKeyConstraint(dialect))
            )
        if not_null:
            constraints.append(
                ColumnConstraint(dialect, branch=ColumnNotNullConstraint(dialect))
            )
        if unique:
            constraints.append(
                ColumnConstraint(dialect, branch=ColumnUniqueConstraint(dialect))
            )
        if default is not None:
            constraints.append(
                ColumnConstraint(dialect, branch=ColumnDefaultConstraint(dialect, default))
            )
        if references is not None:
            table, target = references
            constraints.append(
                ColumnConstraint(
                    dialect,
                    branch=ColumnForeignKeyConstraint(
                        dialect,
                        (ColumnClauses.table(table, dialect, schema), [target]),
                        on_delete=on_delete,
                    ),
                )
            )
        return ColumnDefinition(
            dialect,
            name,
            data_type,
            constraints=constraints or None,
        )

    @staticmethod
    def table(
        name: str, dialect: "SQLDialectBase", schema: Optional[str] = None
    ) -> Table:
        """The ``Table`` object a statement or a reference points at."""
        return Table(dialect, name, schema_name=schema)


class StatementClauses:
    """Builders for the statements that are not a column definition."""

    @staticmethod
    def create_index(
        dialect: "SQLDialectBase",
        index_name: str,
        table_name: str,
        columns: list[str],
        *,
        unique: bool = False,
        schema: Optional[str] = None,
    ) -> CreateIndexStatement:
        """Build a standalone ``CREATE INDEX IF NOT EXISTS``.

        Index names are schema-global in PostgreSQL, which is why every one of
        them carries the ``cm_`` prefix: another service sharing this database
        would otherwise collide on creation and take the whole provisioning
        migration down.  ``schema`` qualifies the *table*; the index name itself
        is an unqualified identifier, because that is how PostgreSQL names
        indexes (``CREATE INDEX name ON schema.table``).

        Indexes are not inlined in ``CREATE TABLE``: PostgreSQL's planner
        suggests the split layout, and the statement refuses an inline index on
        it.
        """
        return CreateIndexStatement(
            dialect,
            index=Index(dialect, index_name),
            table=ColumnClauses.table(table_name, dialect, schema),
            columns=columns,
            unique=unique,
            if_not_exists=True,
        )

    @staticmethod
    def drop_table(
        dialect: "SQLDialectBase", table_name: str, schema: Optional[str] = None
    ) -> DropTableStatement:
        """Build ``DROP TABLE IF EXISTS``."""
        return DropTableStatement(
            dialect,
            ColumnClauses.table(table_name, dialect, schema),
            if_exists=True,
        )


# ── statements ───────────────────────────────────────────────────────────────


def create_schema_statement(
    dialect: "SQLDialectBase", schema: str
) -> CreateSchemaStatement:
    """``CREATE SCHEMA IF NOT EXISTS <schema>``.

    Provisioning a qualified schema has to create the namespace first; without
    this the first ``CREATE TABLE "cm"."…"`` fails on a fresh database.
    """
    return CreateSchemaStatement(
        dialect, Schema(dialect, schema), if_not_exists=True
    )


def create_contacts_table(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_contacts``.

    ``name_normalized`` and ``name_pinyin`` are NOT NULL with no default.  They
    are written by ``SearchableNameMixin.prepare_save_data`` in the same
    statement as ``name``, so a row can never exist with a name and without its
    search forms; the non-null is the backstop for a code path that bypasses the
    hook.

    There is deliberately **no unique constraint** on any of those columns.  Two
    people called 张伟 is a real and common case in an address book, and a
    constraint would put that data outside the database rather than resolve the
    ambiguity.  Near duplicates are reported instead — see
    ``Contact.find_same_name``.

    ``user_id`` is ``TEXT`` and carries **no foreign key**.  It is the row
    owner, an opaque key: the token's ``sub`` in console mode, the local
    ``users.id`` as text in standalone mode.  A foreign key to an account row
    would force a console deployment to keep a local row for every subject just
    to satisfy the constraint — a projection table in disguise.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(CONTACTS, dialect, schema),
        columns=[
            ColumnClauses.definition(
                dialect, "id", PostgresSerialType(dialect), primary_key=True
            ),
            ColumnClauses.definition(
                dialect, "user_id", TextType(dialect), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "name", VarCharType(dialect, length=100), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "name_normalized", VarCharType(dialect, length=100),
                not_null=True,
            ),
            ColumnClauses.definition(
                dialect, "name_pinyin", VarCharType(dialect, length=200),
                not_null=True,
            ),
            ColumnClauses.definition(dialect, "company", VarCharType(dialect, length=200)),
            ColumnClauses.definition(dialect, "title", VarCharType(dialect, length=100)),
            ColumnClauses.definition(
                dialect, "department", VarCharType(dialect, length=100)
            ),
            # DATE, not TIMESTAMPTZ: a birthday has no time-of-day, and verified
            # to round-trip as datetime.date rather than as a datetime.
            ColumnClauses.definition(dialect, "birthday", DateType(dialect)),
            ColumnClauses.definition(dialect, "note", TextType(dialect)),
            ColumnClauses.definition(
                dialect, "avatar_url", VarCharType(dialect, length=500)
            ),
            ColumnClauses.definition(
                dialect, "is_favorite", BooleanType(dialect), not_null=True, default=False
            ),
            ColumnClauses.definition(dialect, "tags", JsonBType(dialect)),
            ColumnClauses.definition(
                dialect, "created_at", TimestampTzType(dialect), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "updated_at", TimestampTzType(dialect), not_null=True
            ),
            ColumnClauses.definition(dialect, "deleted_at", TimestampTzType(dialect)),
        ],
        if_not_exists=True,
    )


def create_contact_points_table(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_contact_points``.

    ``ON DELETE CASCADE`` from ``cm_contacts``: a contact point is a child
    collection with no independent meaning, so once the contact is gone the
    phone numbers are garbage rather than history.  The cost is that a removed
    phone number cannot be recovered; adding ``deleted_at`` and switching to
    ``RESTRICT`` is the change to make if that ever matters.

    There is no ``deleted_at`` column here — hard delete, like the other child
    collection in this schema.

    ``user_id`` is carried in addition to ``contact_id`` so the table can be
    scoped on its own.  It is what lets ``ContactPoint`` be a
    ``UserScopedQuery`` model and therefore independently protected by the same
    enforcement points as every other owned table.  It is ``TEXT`` with no
    foreign key, for the same reason ``cm_contacts.user_id`` is.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(CONTACT_POINTS, dialect, schema),
        columns=[
            ColumnClauses.definition(
                dialect, "id", PostgresSerialType(dialect), primary_key=True
            ),
            ColumnClauses.definition(
                dialect, "user_id", TextType(dialect), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "contact_id", IntegerType(dialect),
                not_null=True,
                references=(CONTACTS, "id"),
                on_delete=ReferentialAction.CASCADE,
                schema=schema,
            ),
            # Closed vocabulary in Python (``ContactPoint.known_kind``); the
            # column is sized for the longest member rather than constrained by
            # the database, so a future kind does not need a DDL change.
            ColumnClauses.definition(
                dialect, "kind", VarCharType(dialect, length=20), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "value", VarCharType(dialect, length=500), not_null=True
            ),
            ColumnClauses.definition(dialect, "label", VarCharType(dialect, length=64)),
            ColumnClauses.definition(
                dialect, "is_primary", BooleanType(dialect), not_null=True, default=False
            ),
            ColumnClauses.definition(
                dialect, "created_at", TimestampTzType(dialect), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "updated_at", TimestampTzType(dialect), not_null=True
            ),
        ],
        if_not_exists=True,
    )


def create_contacts_user_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACTS_USER, CONTACTS, ["user_id"], schema=schema
    )


def create_contacts_user_name_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user_name``."""
    return StatementClauses.create_index(
        dialect,
        IX_CONTACTS_USER_NAME,
        CONTACTS,
        ["user_id", "name_normalized"],
        schema=schema,
    )


def create_contacts_user_deleted_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user_deleted``."""
    return StatementClauses.create_index(
        dialect,
        IX_CONTACTS_USER_DELETED,
        CONTACTS,
        ["user_id", "deleted_at"],
        schema=schema,
    )


def create_contact_points_user_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_user``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACT_POINTS_USER, CONTACT_POINTS, ["user_id"], schema=schema
    )


def create_contact_points_contact_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_contact``."""
    return StatementClauses.create_index(
        dialect,
        IX_CONTACT_POINTS_CONTACT,
        CONTACT_POINTS,
        ["contact_id"],
        schema=schema,
    )


def create_contact_points_user_kind_index(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_user_kind``.

    ``kind`` but not ``value``: a ``%keyword%`` ILIKE cannot use a btree index
    at all, so indexing the searched column for equality would not help, and
    adding it would imply a selectivity that does not exist.
    """
    return StatementClauses.create_index(
        dialect,
        IX_CONTACT_POINTS_USER_KIND,
        CONTACT_POINTS,
        ["user_id", "kind"],
        schema=schema,
    )


def drop_contacts_table(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_contacts``."""
    return StatementClauses.drop_table(dialect, CONTACTS, schema)


def drop_contact_points_table(
    dialect: "SQLDialectBase", schema: Optional[str] = None
) -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_contact_points``."""
    return StatementClauses.drop_table(dialect, CONTACT_POINTS, schema)


#: The CREATE chain in dependency order, by the qualified name the resolver and
#: the CLI address each step by.  A referenced table is created before the one
#: pointing at it; indexes follow the tables they index.  The identity tables
#: precede these, because they are the accounts these rows belong to.
CREATE_STATEMENTS: tuple[str, ...] = (
    f"{__name__}.create_contacts_table",
    f"{__name__}.create_contact_points_table",
    f"{__name__}.create_contacts_user_index",
    f"{__name__}.create_contacts_user_name_index",
    f"{__name__}.create_contacts_user_deleted_index",
    f"{__name__}.create_contact_points_user_index",
    f"{__name__}.create_contact_points_contact_index",
    f"{__name__}.create_contact_points_user_kind_index",
)

#: Children before parents, so no statement has to rely on ``CASCADE``.
DROP_STATEMENTS: tuple[str, ...] = (
    f"{__name__}.drop_contact_points_table",
    f"{__name__}.drop_contacts_table",
)


# ── the plan: what is applied, and in which order ────────────────────────────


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
