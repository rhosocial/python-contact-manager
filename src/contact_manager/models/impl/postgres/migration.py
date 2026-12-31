# src/contact_manager/models/impl/postgres/migration.py
"""Provisioning migration for the contact-manager schema.

The statements are :class:`contact_manager.models.impl.postgres.schema.SchemaStatements`
— the identity library's named queries followed by this service's own — and this
module only hands them to the backend CLI::

    python -m rhosocial.activerecord.backend.impl.postgres named-migration \
        contact_manager.models.impl.postgres.migration.CreateSchema --direction up

``up`` and ``down`` are idempotent by construction: every CREATE is
``IF NOT EXISTS`` and every DROP is ``IF EXISTS``, which is the whole reason
this project has no migration history table.

The deployment's schema (``RHOSOCIAL_CONTACT_DB_SCHEMA``) is read here, at
apply time, rather than compiled into a class attribute: a test that changes
the environment between cases must get the schema it asked for, and a class
body is evaluated once at import.
"""

from __future__ import annotations

from rhosocial.activerecord.backend.migration import MigrationContext, NamedMigration

from ....config import get_schema_name
from .schema import SchemaStatements


class CreateSchema(NamedMigration):
    """Apply the whole schema: identity tables, then the address book."""

    version = "v001_create_schema"

    def up(self, ctx: MigrationContext) -> None:
        ctx.apply(SchemaStatements(ctx.dialect, self.schema_name()).create())

    def down(self, ctx: MigrationContext) -> None:
        ctx.apply(SchemaStatements(ctx.dialect, self.schema_name()).drop())

    @staticmethod
    def schema_name() -> str | None:
        """The deployment's schema, or ``None`` when it declared none."""
        return get_schema_name() or None
