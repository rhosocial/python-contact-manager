"""DDL for the ``cm_contacts`` table.

``name_normalized`` and ``name_pinyin`` are NOT NULL with no default.  They are
written by ``SearchableNameMixin.prepare_save_data`` in the same statement as
``name``, so a row can never exist with a name and without its search forms; the
non-null is the backstop for a code path that bypasses the hook.

There is deliberately **no unique constraint** on any of those columns.  Two
people called 张伟 is a real and common case in an address book, and a constraint
would put that data outside the database rather than resolve the ambiguity.  Near
duplicates are reported instead — see ``Contact.find_same_name``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rhosocial.activerecord.backend.expression import CreateTableExpression
from rhosocial.activerecord.backend.expression.statements import ReferentialAction

from ..models import Contact
from ..tables import CONTACTS
from ._column import TIMESTAMP, column
from .users import TABLE_NAME as USERS_TABLE

if TYPE_CHECKING:
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase

TABLE_NAME = CONTACTS


def create_table_expression(dialect: "SQLDialectBase") -> CreateTableExpression:
    """Build ``CREATE TABLE IF NOT EXISTS cm_contacts`` for the given dialect."""
    columns = [
        column(
            dialect,
            Contact.primary_key_columns()[0],
            "SERIAL",
            primary_key=True,
        ),
        column(
            dialect,
            "user_id",
            "INTEGER",
            not_null=True,
            references=(USERS_TABLE, "id"),
            on_delete=ReferentialAction.RESTRICT,
        ),
        column(dialect, "name", "VARCHAR(100)", not_null=True),
        column(dialect, "name_normalized", "VARCHAR(100)", not_null=True),
        column(dialect, "name_pinyin", "VARCHAR(200)", not_null=True),
        column(dialect, "company", "VARCHAR(200)"),
        column(dialect, "title", "VARCHAR(100)"),
        column(dialect, "department", "VARCHAR(100)"),
        # DATE, not TIMESTAMPTZ: a birthday has no time-of-day, and verified to
        # round-trip as datetime.date rather than as a datetime.
        column(dialect, "birthday", "DATE"),
        column(dialect, "note", "TEXT"),
        column(dialect, "avatar_url", "VARCHAR(500)"),
        column(dialect, "is_favorite", "BOOLEAN", not_null=True, default=False),
        column(dialect, "tags", "JSONB"),
        column(dialect, "created_at", TIMESTAMP, not_null=True),
        column(dialect, "updated_at", TIMESTAMP, not_null=True),
        column(dialect, "deleted_at", TIMESTAMP),
    ]

    return CreateTableExpression(
        dialect=dialect,
        table=TABLE_NAME,
        columns=columns,
        if_not_exists=True,
    )
