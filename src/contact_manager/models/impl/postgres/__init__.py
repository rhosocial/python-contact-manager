# src/contact_manager/models/impl/postgres/__init__.py
"""The PostgreSQL side of the models: the DDL, the plan, and the migration.

Imported from this package rather than from its submodules — the package is the
single import surface, as ``models/__init__.py`` is for the models themselves.

Two files behind it:

* :mod:`.schema` — one named statement per function, the clause builders those
  statements are assembled from, and ``SchemaStatements``, the plan that applies
  the identity library's named queries first and this service's own second.
* :mod:`.migration` — ``CreateSchema``, the named migration the backend CLI
  applies, and the deploy step (``contact-manager-setup-db``) invokes.

``create_all`` / ``drop_all`` are the programmatic form of the same plan, for
tests and CI.  The server does not call them: provisioning is the released deploy
step, so a running process never writes DDL.
"""

from __future__ import annotations

from .migration import CreateSchema
from .schema import (
    DROP_ORDER,
    INDEX_EXPRESSIONS,
    TABLE_EXPRESSIONS,
    SchemaApplier,
    SchemaStatements,
    create_all,
    drop_all,
    schema_objects,
)

__all__ = [
    "DROP_ORDER",
    "INDEX_EXPRESSIONS",
    "TABLE_EXPRESSIONS",
    "CreateSchema",
    "SchemaApplier",
    "SchemaStatements",
    "create_all",
    "drop_all",
    "schema_objects",
]
