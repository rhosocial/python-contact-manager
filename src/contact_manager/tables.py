# src/contact_manager/tables.py
"""Table and index names — the single source of truth for both.

Two consumers have to agree on every name, and neither can be trusted to stay
in step with the other:

* the model, through ``Model.table_name()`` (which is what the ORM renders into
  every statement it generates), and
* the DDL in ``models/impl/postgres/schema.py``, which builds ``CREATE TABLE``
  against the same name.

A typo in either direction is silent at import time and only surfaces as a
relation that does not exist.  Deriving both from one constant removes the class
of bug rather than the instance.

**Identity tables are not this service's.**  ``users``, ``user_infos``,
``password_auths`` and ``local_tokens`` belong to ``rhosocial.user``: their
models, their names and their DDL all live in that library, and this project
provisions them through the library's named queries (with the deployment's
schema) instead of re-declaring them.  What is left here is the address book
itself — ``cm_contacts`` and ``cm_contact_points`` — plus the indexes over them.

**Why the two remaining names keep the ``cm_`` prefix.**  Index names are
schema-global in PostgreSQL (constraint names are not), so two applications
sharing one schema would collide on the second ``CREATE INDEX``.  The identity
tables avoid that by living in the same per-application schema, which is the
isolation the platform now uses; the address-book tables keep their historical
names, and renaming them is not the point — isolation is.
"""

from __future__ import annotations

TABLE_PREFIX = "cm_"

# ── Tables ───────────────────────────────────────────────────────────────────
# Ordered so that a referenced table is declared before the one pointing at it;
# models/impl/postgres/schema.py builds its DDL in the same order and drops in
# reverse.

CONTACTS = TABLE_PREFIX + "contacts"
CONTACT_POINTS = TABLE_PREFIX + "contact_points"

#: Every table this service's own DDL declares, in dependency order.
ALL_TABLES: tuple[str, ...] = (
    CONTACTS,
    CONTACT_POINTS,
)

# ── Indexes ──────────────────────────────────────────────────────────────────
# Schema-global, so every one carries the prefix.  See the module docstring.

IX_CONTACTS_USER = "ix_" + TABLE_PREFIX + "contacts_user"
IX_CONTACTS_USER_NAME = "ix_" + TABLE_PREFIX + "contacts_user_name"
IX_CONTACTS_USER_DELETED = "ix_" + TABLE_PREFIX + "contacts_user_deleted"
IX_CONTACT_POINTS_USER = "ix_" + TABLE_PREFIX + "contact_points_user"
IX_CONTACT_POINTS_CONTACT = "ix_" + TABLE_PREFIX + "contact_points_contact"
IX_CONTACT_POINTS_USER_KIND = "ix_" + TABLE_PREFIX + "contact_points_user_kind"

#: Reverse dependency order for ``DROP TABLE``.  A child is dropped before its
#: parent, so no statement has to rely on ``CASCADE``.
DROP_ORDER: tuple[str, ...] = tuple(reversed(ALL_TABLES))
