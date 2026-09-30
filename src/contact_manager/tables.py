"""Table and index names — the single source of truth for both.

Two consumers have to agree on every table name, and neither can be trusted to
stay in step with the other:

* the model, through ``Model.__table_name__`` (which is what the ORM renders into
  every statement it generates), and
* the DDL in ``schema/``, which builds ``CREATE TABLE`` against the same name.

A typo in either direction is silent at import time and only surfaces as a
relation that does not exist. Deriving both from one constant removes the class
of bug rather than the instance.

**Why every name is prefixed.**  contact-manager and schedule-manager are two
independent services that may be pointed at the *same database and the same
schema* during deployment.  Both need a ``users`` table and an ``api_tokens``
table, and the two have nothing to do with each other: an account in one service
is invisible to the other, and a token issued by one is rejected by the other
because ``User.resolve_token`` only ever looks at ``cm_api_tokens``.  Prefixing
keeps the two sets of tables disjoint without needing a separate schema or a
separate database.

**Index names are schema-global; constraint names are not.**  That asymmetry is
why this module covers indexes too.  A ``UNIQUE`` constraint may be anonymous in
the DDL and Postgres will name it after the table and column, but two services
both calling an index ``ix_users_username`` would collide on the second
``CREATE INDEX`` and the first one to boot would win.  Constraint names such as
``pk_id`` or ``fk_user_id`` are scoped to their table, so they need no prefix and
are still left anonymous for Postgres to generate.

Changing ``TABLE_PREFIX`` is the only edit required to move this service onto a
different namespace.
"""

from __future__ import annotations

TABLE_PREFIX = "cm_"

# ── Tables ───────────────────────────────────────────────────────────────────
# Ordered so that a referenced table is declared before the one pointing at it;
# schema/__init__.py builds its DDL in the same order and drops in reverse.

USERS = TABLE_PREFIX + "users"
API_TOKENS = TABLE_PREFIX + "api_tokens"
API_TOKEN_SCOPES = TABLE_PREFIX + "api_token_scopes"
CONTACTS = TABLE_PREFIX + "contacts"
CONTACT_POINTS = TABLE_PREFIX + "contact_points"

#: Every table this service owns, in dependency order.  ``db.MODELS`` and
#: ``schema.TABLE_EXPRESSIONS`` both derive from their own lists; this is the
#: third place the same set is named, kept adjacent to the names themselves so
#: adding a table is a single obvious edit.
ALL_TABLES: tuple[str, ...] = (
    USERS,
    API_TOKENS,
    API_TOKEN_SCOPES,
    CONTACTS,
    CONTACT_POINTS,
)

# ── Indexes ──────────────────────────────────────────────────────────────────
# Must be prefixed, see the module docstring.

IX_API_TOKENS_USER = "ix_" + TABLE_PREFIX + "api_tokens_user"
IX_API_TOKEN_SCOPES_SCOPE = "ix_" + TABLE_PREFIX + "api_token_scopes_scope"
IX_CONTACTS_USER = "ix_" + TABLE_PREFIX + "contacts_user"
IX_CONTACTS_USER_NAME = "ix_" + TABLE_PREFIX + "contacts_user_name"
IX_CONTACTS_USER_DELETED = "ix_" + TABLE_PREFIX + "contacts_user_deleted"
IX_CONTACT_POINTS_USER = "ix_" + TABLE_PREFIX + "contact_points_user"
IX_CONTACT_POINTS_CONTACT = "ix_" + TABLE_PREFIX + "contact_points_contact"
IX_CONTACT_POINTS_USER_KIND = "ix_" + TABLE_PREFIX + "contact_points_user_kind"

#: Reverse dependency order for ``DROP TABLE``.  A child is dropped before its
#: parent, so no statement has to rely on ``CASCADE``.
DROP_ORDER: tuple[str, ...] = tuple(reversed(ALL_TABLES))
