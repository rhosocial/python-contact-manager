# src/contact_manager/schema/queries.py
"""Named DDL definitions for the address-book tables.

Every statement this service needs is one plain function here: it takes the
PostgreSQL dialect and, optionally, the schema to qualify, and returns the typed
DDL statement built on that dialect, so it is executable by name through the
backend CLI::

    python -m rhosocial.activerecord.backend.impl.postgres named-expression \
        contact_manager.schema.queries.create_contacts_table \
        --db-file … --param schema=cm

These functions are the only place the address-book schema is written down.
``schema/__init__`` orders them, ``schema/migrations.py`` applies them, and the
offline tests render the same objects, so a column cannot be added here and
missing from one of the other two.

The identity tables are **not** here.  ``users``, ``user_infos``,
``password_auths`` and ``local_tokens`` are ``rhosocial.user``'s declarations,
applied through that library's named queries with the same ``schema`` — one
definition, owned by the library that also owns the models.

Everything is ``IF NOT EXISTS``.  There is no migration path: the DDL is the
schema, and a database carrying an older shape is not something this project
upgrades in place.

**The row owner is text, in one column type, in both identity modes**
(``cm_contacts.user_id`` / ``cm_contact_points.user_id``).  A deployment that
changes identity mode does not change the schema, and the ownership predicate
stays one shape.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from rhosocial.activerecord.backend.expression import (
    CreateIndexStatement,
    CreateTableStatement,
    CreateSchemaStatement,
    DropTableStatement,
)
from rhosocial.activerecord.backend.expression.objects import Schema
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

from ..tables import (
    CONTACT_POINTS,
    CONTACTS,
    IX_CONTACT_POINTS_CONTACT,
    IX_CONTACT_POINTS_USER,
    IX_CONTACT_POINTS_USER_KIND,
    IX_CONTACTS_USER,
    IX_CONTACTS_USER_DELETED,
    IX_CONTACTS_USER_NAME,
)
from ._column import ColumnClauses, StatementClauses

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase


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
