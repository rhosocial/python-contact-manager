"""Table and index names -- the single source of truth for both.

Two consumers have to agree on every table name, and neither can be trusted to
stay in step with the other:

* the model, through ``Model.table_name()`` (what the ORM renders into every
  statement it generates), and
* the DDL in ``schema/``, which builds ``CREATE TABLE`` against the same name.

A typo in either direction is silent at import time and only surfaces as a
relation that does not exist.  Deriving both from one constant removes the class
of bug rather than the instance.

Only this service's domain tables are listed here.  Accounts, credentials and
access tokens belong to the deployment's identity application, which names them
in its own package; this service reads them and never creates them.

**Index names are schema-global; constraint names are not.**  A ``UNIQUE``
constraint may be anonymous in the DDL and Postgres will name it after the
table and column, but two services both calling an index
``ix_contacts_user`` would collide on the second ``CREATE INDEX``.  Hence the
``cm_`` prefix on every table and index name.

Changing ``TABLE_PREFIX`` is the only edit required to move this service onto a
different namespace.
"""

from __future__ import annotations

TABLE_PREFIX = "cm_"

# -- Tables -------------------------------------------------------------------
# Ordered so that a referenced table is declared before the one pointing at it;
# schema/__init__.py builds its DDL in the same order and drops in reverse.

CONTACTS = TABLE_PREFIX + "contacts"
CONTACT_POINTS = TABLE_PREFIX + "contact_points"

#: Every table this service owns, in dependency order.
ALL_TABLES: tuple[str, ...] = (
    CONTACTS,
    CONTACT_POINTS,
)

# -- Indexes ------------------------------------------------------------------
# Must be prefixed, see the module docstring.

IX_CONTACTS_USER = "ix_" + TABLE_PREFIX + "contacts_user"
IX_CONTACTS_USER_NAME = "ix_" + TABLE_PREFIX + "contacts_user_name"
IX_CONTACTS_USER_DELETED = "ix_" + TABLE_PREFIX + "contacts_user_deleted"
IX_CONTACT_POINTS_USER = "ix_" + TABLE_PREFIX + "contact_points_user"
IX_CONTACT_POINTS_CONTACT = "ix_" + TABLE_PREFIX + "contact_points_contact"
IX_CONTACT_POINTS_USER_KIND = "ix_" + TABLE_PREFIX + "contact_points_user_kind"

#: Reverse dependency order for ``DROP TABLE``.  A child is dropped before its
#: parent, so no statement has to rely on ``CASCADE``.
DROP_ORDER: tuple[str, ...] = tuple(reversed(ALL_TABLES))
