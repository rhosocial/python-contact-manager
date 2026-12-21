"""DDL for the ``cm_contact_points`` table.

``ON DELETE CASCADE`` from ``cm_contacts``: a contact point is a child collection
with no independent meaning, so once the contact is gone the phone numbers are
garbage rather than history.  Same reasoning as any child collection: once the
parent is gone the rows have no independent meaning.
The cost is that a removed phone number cannot be recovered; adding
``deleted_at`` and switching to ``RESTRICT`` is the change to make if that ever
matters.

There is no ``deleted_at`` column here — hard delete, like the other child
collection in this schema.

``user_id`` is carried in addition to ``contact_id`` so the table can be scoped
on its own.  It is not redundant in the isolation sense: it is what lets
``ContactPoint`` be a ``UserScopedQuery`` model and therefore independently
protected by the same three enforcement points as every other owned table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rhosocial.activerecord.backend.expression.objects import Table
from rhosocial.activerecord.backend.expression.statements import (
    CreateTableStatement,
    ReferentialAction,
)

from ..models import ContactPoint
from ..tables import CONTACT_POINTS
from ._column import TIMESTAMP, column
from .contacts import TABLE_NAME as CONTACTS_TABLE

if TYPE_CHECKING:
    from rhosocial.activerecord.backend.expression.bases import SQLDialectBase

TABLE_NAME = CONTACT_POINTS


def create_table_expression(dialect: SQLDialectBase) -> CreateTableStatement:
    """Build ``CREATE TABLE IF NOT EXISTS cm_contact_points``."""
    columns = [
        column(
            dialect,
            ContactPoint.primary_key_columns()[0],
            "SERIAL",
            primary_key=True,
        ),
        column(
            dialect,
            "user_id",
            "VARCHAR(255)",
            not_null=True,
        ),
        column(
            dialect,
            "contact_id",
            "INTEGER",
            not_null=True,
            references=(CONTACTS_TABLE, "id"),
            on_delete=ReferentialAction.CASCADE,
        ),
        # Closed vocabulary in Python (``ContactPoint.known_kind``); the column is
        # sized for the longest member rather than constrained by the database, so
        # a future kind does not need a DDL change to be addable.
        column(dialect, "kind", "VARCHAR(20)", not_null=True),
        column(dialect, "value", "VARCHAR(500)", not_null=True),
        column(dialect, "label", "VARCHAR(64)"),
        column(dialect, "is_primary", "BOOLEAN", not_null=True, default=False),
        column(dialect, "created_at", TIMESTAMP, not_null=True),
        column(dialect, "updated_at", TIMESTAMP, not_null=True),
    ]

    return CreateTableStatement(
        dialect=dialect,
        table=Table(dialect, TABLE_NAME),
        columns=columns,
        if_not_exists=True,
    )
