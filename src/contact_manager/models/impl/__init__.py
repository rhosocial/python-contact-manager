# src/contact_manager/models/impl/__init__.py
"""The dialect-specific half of the models.

The ORM layer is dialect-neutral: ``models/base.py``, ``models/contact.py`` and
``models/contact_point.py`` declare Python-side behaviour and the
storage-independent shape of the columns.  What a particular database has to be
told — the statements that create the tables and their indexes, and the migration
the backend CLI applies — belongs to that database, so it lives one level down,
under ``impl/<dialect>/``.

Only PostgreSQL is implemented, because it is the one supported deployment
backend: ``impl/postgres/schema.py`` owns the statements and the plan that orders
them, ``impl/postgres/migration.py`` owns the named migration, and
``impl/postgres/__init__.py`` is the import surface for both.

The SQLite backend appears nowhere here.  It is test scaffolding only — an
in-memory store in which ``tests/`` creates the identity library's tables so that
the real password, session and token code can run without a network.  The
address book's DDL is PostgreSQL-specific and is never rendered for it, so there
is no second dialect to declare.
"""
