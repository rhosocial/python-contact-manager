# src/contact_manager/schema/queries.py
"""Named DDL definitions for the contact-manager PostgreSQL schema.

Every statement this service needs is one plain function here: it takes the
PostgreSQL dialect and returns the typed DDL statement built on that dialect,
so it is executable by name through the backend CLI::

    python -m rhosocial.activerecord.backend.impl.postgres named-expression \
        contact_manager.schema.queries -e create_contacts_table

These functions are the only place the schema is written down.
``schema/__init__`` orders them, ``schema/migrations.py`` applies them, and the
offline tests render the same objects, so a column cannot be added here and
missing from one of the other two.

Every name comes from :mod:`contact_manager.tables`, so the DDL and the models
cannot drift, and both stay inside the ``cm_`` namespace that keeps this
service's tables disjoint from another service's in a shared database.

Everything is ``IF NOT EXISTS``.  There is no migration path: the DDL is the
schema, and a database carrying an older shape is not something this project
upgrades in place.

**The row owner is text, in one column type, in both identity modes**
(``cm_contacts.user_id`` / ``cm_contact_points.user_id`` / ``cm_users.id`` /
``cm_api_tokens.user_id``).  A deployment that changes identity mode does not
change the schema, and the ownership predicate stays one shape.  This is a
column-type change, not a data migration: an existing development database is
rebuilt from ``drop_all`` + ``create_all`` (or ``CreateSchema.down`` then
``up``), which is the only kind of schema change this project performs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rhosocial.activerecord.backend.expression import (
    CreateIndexStatement,
    CreateTableStatement,
    DropTableStatement,
    TableConstraint,
    TablePrimaryKeyConstraint,
)
from rhosocial.activerecord.backend.expression.statements import ReferentialAction
from rhosocial.activerecord.backend.expression.types import (
    BooleanType,
    CharType,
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
    API_TOKEN_SCOPES,
    API_TOKENS,
    CONTACT_POINTS,
    CONTACTS,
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
from ._column import ColumnClauses, StatementClauses

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase


def create_users_table(dialect: "SQLDialectBase") -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_users``.

    The primary key is ``TEXT``, not a sequence: the row owner is an opaque
    key in both identity modes, and the application generates it.  In ``local``
    (standalone) mode that is a UUID minted by :class:`User`; an ``agentplane``
    (console) deployment keys rows by the token's ``sub`` and never reads this
    table at all.  One column type serves both, which is what keeps the
    ownership predicate from acquiring a mode branch.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(USERS, dialect),
        columns=[
            ColumnClauses.definition(
                dialect, "id", TextType(dialect), primary_key=True
            ),
            ColumnClauses.definition(
                dialect, "username", VarCharType(dialect, length=64),
                not_null=True, unique=True,
            ),
            ColumnClauses.definition(
                dialect, "is_active", BooleanType(dialect), not_null=True, default=True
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


def create_tokens_table(dialect: "SQLDialectBase") -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_api_tokens``.

    ``user_id`` is ``TEXT`` — the same opaque key as ``cm_users.id`` — and
    ``ON DELETE RESTRICT``, because the token is a credential with its own life
    and deleting a user must not silently destroy it.  Like ``cm_users``, this
    table only exists for standalone deployments; a console deployment never
    reads it on a request path.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(API_TOKENS, dialect),
        columns=[
            ColumnClauses.definition(
                dialect, "id", PostgresSerialType(dialect), primary_key=True
            ),
            ColumnClauses.definition(
                dialect, "user_id", TextType(dialect),
                not_null=True,
                references=(USERS, "id"),
                on_delete=ReferentialAction.RESTRICT,
            ),
            ColumnClauses.definition(
                dialect, "token_hash", CharType(dialect, length=64),
                not_null=True, unique=True,
            ),
            ColumnClauses.definition(dialect, "label", VarCharType(dialect, length=64)),
            ColumnClauses.definition(dialect, "expires_at", TimestampTzType(dialect)),
            ColumnClauses.definition(dialect, "revoked_at", TimestampTzType(dialect)),
            ColumnClauses.definition(
                dialect, "created_at", TimestampTzType(dialect), not_null=True
            ),
            ColumnClauses.definition(
                dialect, "updated_at", TimestampTzType(dialect), not_null=True
            ),
        ],
        if_not_exists=True,
    )


def create_token_scopes_table(dialect: "SQLDialectBase") -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_api_token_scopes``.

    ``api_token_id`` is ``CASCADE`` — the scope rows are a child collection with
    no independent meaning, so they are garbage once the token is gone.

    The composite primary key is the one constraint in this schema whose name
    reaches the SQL.  It is derived from the table, because constraint names
    share one namespace with index names and a name written out by hand outlives
    the table it belongs to — keeping the old one blocked ``CREATE TABLE`` on the
    renamed table with "relation already exists".
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(API_TOKEN_SCOPES, dialect),
        columns=[
            ColumnClauses.definition(
                dialect, "api_token_id", IntegerType(dialect),
                not_null=True,
                references=(API_TOKENS, "id"),
                on_delete=ReferentialAction.CASCADE,
            ),
            ColumnClauses.definition(
                dialect, "scope", VarCharType(dialect, length=64), not_null=True
            ),
        ],
        table_constraints=[
            TableConstraint(
                dialect,
                branch=TablePrimaryKeyConstraint(dialect, ["api_token_id", "scope"]),
                name=f"pk_{API_TOKEN_SCOPES}",
            )
        ],
        if_not_exists=True,
    )


def create_contacts_table(dialect: "SQLDialectBase") -> CreateTableStatement:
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

    ``user_id`` is ``TEXT`` and carries **no foreign key**.  It is the row owner,
    an opaque key: the token's ``sub`` in console mode, a locally generated
    UUID in standalone mode.  A foreign key to ``cm_users`` would force a
    console deployment to keep a local account row for every Keycloak subject
    just to satisfy the constraint — a projection table in disguise, and exactly
    what the identity contract says not to build.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(CONTACTS, dialect),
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


def create_contact_points_table(dialect: "SQLDialectBase") -> CreateTableStatement:
    """``CREATE TABLE IF NOT EXISTS cm_contact_points``.

    ``ON DELETE CASCADE`` from ``cm_contacts``: a contact point is a child
    collection with no independent meaning, so once the contact is gone the
    phone numbers are garbage rather than history.  Same reasoning as
    ``api_token_scopes`` → ``api_tokens``.  The cost is that a removed phone
    number cannot be recovered; adding ``deleted_at`` and switching to
    ``RESTRICT`` is the change to make if that ever matters.

    There is no ``deleted_at`` column here — hard delete, like the other child
    collection in this schema.

    ``user_id`` is carried in addition to ``contact_id`` so the table can be
    scoped on its own.  It is not redundant in the isolation sense: it is what
    lets ``ContactPoint`` be a ``UserScopedQuery`` model and therefore
    independently protected by the same enforcement points as every other
    owned table.  It is ``TEXT`` with no foreign key, for the same reason
    ``cm_contacts.user_id`` is: the owner is the caller's opaque key, not a
    local account row.
    """
    return CreateTableStatement(
        dialect=dialect,
        table=ColumnClauses.table(CONTACT_POINTS, dialect),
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


def create_tokens_user_index(dialect: "SQLDialectBase") -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_api_tokens_user``."""
    return StatementClauses.create_index(
        dialect, IX_API_TOKENS_USER, API_TOKENS, ["user_id"]
    )


def create_token_scopes_scope_index(dialect: "SQLDialectBase") -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_api_token_scopes_scope``."""
    return StatementClauses.create_index(
        dialect, IX_API_TOKEN_SCOPES_SCOPE, API_TOKEN_SCOPES, ["scope"]
    )


def create_contacts_user_index(dialect: "SQLDialectBase") -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user``."""
    return StatementClauses.create_index(dialect, IX_CONTACTS_USER, CONTACTS, ["user_id"])


def create_contacts_user_name_index(
    dialect: "SQLDialectBase",
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user_name``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACTS_USER_NAME, CONTACTS, ["user_id", "name_normalized"]
    )


def create_contacts_user_deleted_index(
    dialect: "SQLDialectBase",
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contacts_user_deleted``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACTS_USER_DELETED, CONTACTS, ["user_id", "deleted_at"]
    )


def create_contact_points_user_index(
    dialect: "SQLDialectBase",
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_user``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACT_POINTS_USER, CONTACT_POINTS, ["user_id"]
    )


def create_contact_points_contact_index(
    dialect: "SQLDialectBase",
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_contact``."""
    return StatementClauses.create_index(
        dialect, IX_CONTACT_POINTS_CONTACT, CONTACT_POINTS, ["contact_id"]
    )


def create_contact_points_user_kind_index(
    dialect: "SQLDialectBase",
) -> CreateIndexStatement:
    """``CREATE INDEX IF NOT EXISTS ix_cm_contact_points_user_kind``.

    ``kind`` but not ``value``: a ``%keyword%`` ILIKE cannot use a btree index
    at all, so indexing the searched column for equality would not help, and
    adding it would imply a selectivity that does not exist.  See the trigram
    recipe in ``.claude/rules/database-conventions.md``.
    """
    return StatementClauses.create_index(
        dialect, IX_CONTACT_POINTS_USER_KIND, CONTACT_POINTS, ["user_id", "kind"]
    )


def drop_users_table(dialect: "SQLDialectBase") -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_users``."""
    return StatementClauses.drop_table(dialect, USERS)


def drop_tokens_table(dialect: "SQLDialectBase") -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_api_tokens``."""
    return StatementClauses.drop_table(dialect, API_TOKENS)


def drop_token_scopes_table(dialect: "SQLDialectBase") -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_api_token_scopes``."""
    return StatementClauses.drop_table(dialect, API_TOKEN_SCOPES)


def drop_contacts_table(dialect: "SQLDialectBase") -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_contacts``."""
    return StatementClauses.drop_table(dialect, CONTACTS)


def drop_contact_points_table(dialect: "SQLDialectBase") -> DropTableStatement:
    """``DROP TABLE IF EXISTS cm_contact_points``."""
    return StatementClauses.drop_table(dialect, CONTACT_POINTS)


#: The CREATE chain in dependency order, by the qualified name the resolver and
#: the CLI address each step by.  A referenced table is created before the one
#: pointing at it; indexes follow the tables they index.
CREATE_STATEMENTS: tuple[str, ...] = (
    f"{__name__}.create_users_table",
    f"{__name__}.create_tokens_table",
    f"{__name__}.create_token_scopes_table",
    f"{__name__}.create_contacts_table",
    f"{__name__}.create_contact_points_table",
    f"{__name__}.create_tokens_user_index",
    f"{__name__}.create_token_scopes_scope_index",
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
    f"{__name__}.drop_token_scopes_table",
    f"{__name__}.drop_tokens_table",
    f"{__name__}.drop_users_table",
)
