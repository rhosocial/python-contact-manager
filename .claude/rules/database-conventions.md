# Database Conventions

## Table and index names

Never write a table or index name out by hand. Every name comes from
`src/contact_manager/tables.py`, which the model (`table_name()`) and the DDL
(`models/impl/postgres/schema.py`) both import.

```python
from ..tables import CONTACTS

class Contact(...):
    @classmethod
    def table_name(cls) -> str:
        return CONTACTS
```

A typo in either the model or the DDL is silent at import time and only surfaces
as a relation that does not exist, so the two are derived from one constant
instead of being kept in step by hand.

Prefixes are not decoration — see rule 11 in `AGENTS.md`. Index names in
particular are schema-global in PostgreSQL (constraint names are not), so two
services both calling an index `ix_users_username` collide on the second
`CREATE INDEX`. Let constraints stay anonymous so Postgres names them after the
table and column.

## Model Pattern

Models live in `src/contact_manager/models/`, one class per file, and are
imported from the package rather than from submodules:

```python
from .models import Contact
```

```python
class MyModel(UserOwnedMixin, JsonbListMixin,
              DefaultTimestampMixin, DefaultAsyncSoftDeleteMixin, AsyncActiveRecord):
    __primary_key__ = "id"              # single column; "id" is an Optional[int]
    __query_class__ = UserScopedQuery   # only if it is owned by a user

    @classmethod
    def table_name(cls) -> str:
        return MY_TABLE                 # from tables.py

    id: Optional[int] = None
    # ... fields
```

Import them from the package, never from `models.contact` directly — the
package `__init__` is the single import surface.

## User Scoping

Read scoping lives in `UserScopedQuery.__init__` (`models/base.py`), which
attaches the current identity to `where_clause` at construction time.
`Model.query()` is `return cls.__query_class__(cls)`
(`base/query_mixin.py:135`), so one override covers every terminal method —
`all`, `one`, `count`, `exists`, `aggregate`, `sum_`, `avg`, `min_`, `max_`,
`update_all`, `delete_all` — and any added later.

Do **not** override the terminal methods instead. The execution paths are not
unified: `count` and the numeric aggregates funnel into
`await self.aggregate()` (`aggregate.py:450`) while `all()` goes through
`self.to_sql()`. Missing one of those patches raises nothing and silently
returns another user's rows.

Write scoping lives in `UserOwnedMixin.prepare_save_data`, which the framework
chains along the MRO (`base/base.py:1074-1081`). It overwrites `user_id` on
both INSERT and UPDATE, so ownership can never be supplied by a caller.

Note what it does *not* cover: a foreign key such as `contact_point.contact_id`
is caller-supplied. Rules 9 and 10 in `AGENTS.md` cover that.

Assert the contract in tests by inspecting generated SQL, which needs no
database.  The bound value is the row owner, a text key in both identity modes:

```python
with as_user("d1a2b3c4-sub-or-uuid"):
    assert '"user_id" = %s' in Contact.query().to_sql()[0]
```

`Contact.unscoped()` is the management-plane escape hatch. It is never reachable
from an MCP tool or a business command, and it also bypasses the soft-delete
filter.

## Forbidden Query Paths

Do not read `cm_contacts`, `cm_contact_points`, or the identity tables
(`users`, `user_infos`, `password_auths`, `local_tokens`) through `CTEQuery`,
`SetOperationQuery` or `backend.execute`. They bypass `Model.query()` and are the only route that can
miss the user filter. Raw SQL does not appear in application code at all: the
schema is assembled in `models/impl/postgres/schema.py`, and no query is written
by hand anywhere in `src/`.

## Joins

`AsyncJoinQueryMixin` is available, but a join to a second owned table is almost
certainly wrong here, for two reasons:

1. There is no `distinct()` on a query. `is_distinct` only reaches aggregate
   function expressions (`backend/expression/core.py:134`,
   `backend/expression/aggregates.py:44`), so a `JOIN` to a one-to-many child
   returns one row per child and both `total` and the page are wrong.
2. The child table would sit in the FROM clause, where the user filter — which
   only knows the *main* model's `user_id` — has no handle on it.

`Contact.search` resolves matching ids from `cm_contact_points` first and then
queries contacts with `id in_(...)`. Two statements, both through
`Model.query()`.

**`in_([])` is a syntax error.** An empty list or tuple renders
`WHERE "id" IN ()`, which PostgreSQL rejects outright. Any code that builds an
`in_()` from a query result must short-circuit when the list is empty. This is
not hypothetical: searching for a term that appears only in a phone number
produces an empty id list on the common path.

The field proxy's methods are `in_`, `not_in`, `between`, `ilike`, `like`,
`is_null`, `is_not_null`, `is_true`, `is_false`, plus the comparison operators.
There is **no** `in_list` and **no** `is_` on a column — `query/range.py`'s
`in_list` belongs to range queries, and `in_list` / `is_` raise `AttributeError`.

To aggregate a child collection into its parent as extra data, use a
`DerivedField` with a correlated subquery and `array_agg` — the way `Contact`
presents `point_list`. A subquery's FROM is closed, so isolation there is a
property of the SQL shape rather than something to remember.

Two things about that pattern, both found by running it:

- `array_agg` over zero rows returns `NULL`, so the derived value is `None`, not
  `[]`. Guard at the tool boundary.
- `json_build_object`'s string keys must be passed as
  `Parameter(dialect, "key", inline=True)`. Passed as bare strings the ORM
  binds them as parameters, the function is `VARIADIC "any"`, and PostgreSQL
  fails with `could not determine data type of parameter $1`.

Select derived fields through `find_one(id, derived=True)` or
`derived=["field_name"]`, never by passing them to `select()` — the class
attribute is a `DerivedField` descriptor, and `select()` rejects it with
`TypeError: Column must be str or BaseExpression`.

## JSONB

There is **no containment operator on the field proxy.**  A `Column` exposes
`as_`, `between`, `cast`, `collate`, `ilike`, `in_`, `is_false`, `is_not_null`,
`is_not_true`, `is_null`, `is_true`, `like`, `not_in` and the comparison
operators — no `@>`, no `contains`, no `has_key`.  `json_extract`,
`json_build_object`, `json_objectagg` and `json_arrayagg` exist as functions, but
none of them answers "does this array contain this element".

So `cm_contacts.tags` is filtered by casting to text and matching the element
*with its JSON quotes*:

```python
needle = json.dumps(tag, ensure_ascii=False)
q = q.where(cls.c.tags.cast("TEXT").ilike(f"%{needle}%"))
```

The cast is **required, not a refinement**: PostgreSQL has no `jsonb ~~* unknown`
operator, so `"tags" ILIKE $1` is an error rather than an imprecise match.  The
quotes are what make it exact — the text form of a JSONB array is
`["friend", "work"]`, so `%"friend"%` cannot also match an element called
`friendship`.  `json.dumps` reproduces the same escaping, so a tag containing a
quote or backslash still matches exactly.

## Derived fields: `Parameter(..., inline=True)`

`json_build_object`'s string arguments are rendered as **bound parameters**, and
the function is declared `VARIADIC "any"`, so PostgreSQL cannot infer a type for
them and fails the whole statement with `could not determine data type of
parameter $1`.  The keys have to be inlined:

```python
json_build_object(dialect,
    Parameter(dialect, "id", inline=True),    Point.c.id,
    Parameter(dialect, "kind", inline=True),  Point.c.kind)
```

`Parameter` is the one node that decides, per position, whether a value becomes
a bound placeholder or escaped SQL text; `inline=True` is the second.  It
replaced the old `Literal(..., inline_literals=True)`, which no longer exists.

## Hard delete is not available on a soft-deleting model

`Contact` mixes in `DefaultAsyncSoftDeleteMixin`, and `delete()` is a soft
delete: it sets `deleted_at`.  There is no hard-delete path in the model layer,
so `ON DELETE CASCADE` from `cm_contact_points` never fires through the
application.  The constraint is a safety net for whoever does remove the row
eventually — an administrator, a retention job.  A test that wants to check the
constraint has to issue the `DELETE` itself; see `test_live.py`.

## Async Usage

All DB methods are async — always `await`:

```python
await model.save()
await Model.find_one(id)
await Model.find_all()
await Model.query().where(...).all()
await Model.query().where(...).count()
await model.delete()
```

## Mixins

- `DefaultTimestampMixin` — auto-manages `created_at` and `updated_at`
- `DefaultAsyncSoftDeleteMixin` — adds `deleted_at`; soft delete only
- `UserScopedQuery` / `UserOwnedMixin` / `JsonbListMixin` — see `models/base.py`
- `CompositePKMixin` — for a child table keyed by `(parent_id, scope)`

## Column Reference

Use `Model.c.column_name` for type-safe column references in queries:

```python
await Contact.query().where(Contact.c.is_favorite.is_(True)).all()
```

## Pydantic Validation

Models inherit from `pydantic.BaseModel` via `ActiveRecordBase`. Use:

- `@field_validator("field_name")` for per-field validation
- `@model_validator(mode="after")` for cross-field validation
- `validate_record()` classmethod for business rules

Validation runs automatically before `save()`.

A `prepare_save_data` hook is the place for anything **derived**, so it cannot
drift from its source. `name_normalized` and `name_pinyin` are both written
there, in the same hook that writes `name`, which is why a rename cannot leave a
stale search column behind.

`_prepare_save_data` (`base/base.py:1076-1082`) walks the **entire** MRO and calls
`prepare_save_data` on every `IDataPreparationBehavior` subclass, threading each
return value into the next. Three mixins compose.

Two consequences:

- **Order is the class declaration order.** `Contact(UserOwnedMixin, PinyinMixin,
  JsonbListMixin, ...)` forces `user_id` first, then computes pinyin, then
  serialises JSON lists.
- **Never subclass a mixin.** The loop condition is
  `issubclass(base, IDataPreparationBehavior)`, so a subclass of a mixin appears
  twice in the MRO and its hook runs twice. Mix in flat.

On UPDATE the payload holds only dirty fields (`base/base.py:1072`), so a
`prepare_save_data` that derives from `name` naturally does nothing when `name`
was not changed. No `is_new` check is needed for that.

## DDL / Schema Setup

Schema creation is **not** exposed in MCP/CLI tools (it would be a privilege
escalation), and the running service never writes DDL: provisioning is a deploy
step. Use the standalone script:

```bash
contact-manager-setup-db
```

It hands the work to the PostgreSQL backend CLI, which is also usable directly:

```bash
python -m rhosocial.activerecord.backend.impl.postgres named-migration \
    contact_manager.models.impl.postgres.migration.CreateSchema --direction up
```

The statements are the named queries in `models/impl/postgres/schema.py`: plain
functions that take the dialect and return typed PostgreSQL DDL, addressable one
by one through `named-expression <module>.<function>`. `SchemaStatements` in the
same file orders them (identity tables first), `models/impl/postgres/migration.py`
hands that plan to the CLI, and `models/impl/postgres/__init__.py` exposes the
same definitions to the tests through `resolve_named_expression`, so the schema
is written down once.

There is no migration path. Every CREATE is `IF NOT EXISTS` and every DROP is
`IF EXISTS`, and a database carrying an older shape is not upgraded in place.
A column-type change is applied by dropping and re-creating the schema
(`CreateSchema --direction down` then `up`, or the tests' `drop_all` +
`create_all`), which is the only schema change this project performs — never an
in-place `ALTER`.

Indexes are standalone `CreateIndexStatement`s: PostgreSQL's planner suggests the
split layout, and an inline index is refused on it.

`ON DELETE` follows the nature of the relationship, not a single rule.  In the
identity library (`rhosocial.user`), the profile row, the password credentials and
the local tokens point at `users` with `CASCADE` — an account's children have no
independent meaning once the account is gone.  `cm_contact_points.contact_id` uses
`CASCADE` for the same reason (a child collection).

**`cm_contacts.user_id` and `cm_contact_points.user_id` carry no foreign key.**
They hold the row owner, an opaque text key (the token's `sub` in console mode,
the local `users.id` as text in standalone mode). A `REFERENCES users(id)` would
force a console deployment to keep a local account row for every Keycloak subject
just to satisfy the constraint — a projection table in disguise. Ownership is
enforced by `UserScopedQuery` (reads) and `UserOwnedMixin` (writes), not by the
database.

## Column types

Column types are the expression-layer *typed* nodes — `PostgresSerialType`,
`VarCharType(length=...)`, `CharType(length=...)`, `TextType`, `DateType`,
`BooleanType`, `TimestampTzType`, `JsonBType` — bound to the dialect in
`models/impl/postgres/schema.py`. The dialect's `parse_type()` is gone: storage is
declared,
not parsed from a string. A `DATE` column round-trips to `datetime.date`, so
`cm_contacts.birthday` is `DateType` and not a `TIMESTAMPTZ` standing in for it.

## Trigram index (recipe, verified, currently unused)

`pg_trgm` is deliberately absent — see `AGENTS.md` for the trigger to add it.
The recipe below was run end to end and works, so it is recorded rather than
left to be rediscovered:

```python
await backend.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")   # the one raw string
ix = CreateIndexStatement(
    dialect, index=Index(dialect, "ix_cm_contact_points_value_trgm"),
    table=Table(dialect, CONTACT_POINTS),
    columns=[RawSQL(dialect, "value gin_trgm_ops")],
    index_type="gin", if_not_exists=True,
)
await backend.execute(*ix.to_sql())
```

`CreateIndexStatement.columns` accepts `BaseExpression`, not just `str`, which is
what makes the opclass expressible. The statement also supports
`where` (partial), `include` and `concurrent`.
`models/impl/postgres/schema.py`'s `StatementClauses.create_index()` currently
takes only `list[str]` and exposes no `index_type`; widening it is part of adding
this.

## Backend Configuration

`Model.configure()` is per-class: each call constructs a new backend instance
and opens its own connection. Configuring several models therefore yields
several connections, and a transaction opened through one model does not cover
statements issued through another.

Always go through `db.create_pool()` and one of its two scopes:

```python
# A server request: the pool's per-task ContextVar, safe under concurrency.
async with request_scope(pool) as backend:
    ...

# A one-shot CLI process or a test: also binds Model.__backend__.
async with connection(pool) as backend:
    ...
```

The Postgres backend keeps a single connection and its transaction state is
instance-level, so a nested `backend.transaction()` would commit the enclosing
unit's work early. `db.transaction()` joins an already-open transaction instead
of starting a new one — use it for any multi-statement model operation. A soft-deleted
`Contact` plus a delete on its points is exactly such an operation.

## Detecting unique-constraint violations

`models/impl/postgres/schema.py` builds `UNIQUE` columns without a name, so PostgreSQL
generates names like `user_infos_username_key`. Match on the table name, not on a
remembered constraint name:

```python
if "user_infos" in str(exc) and "unique" in str(exc).lower():
```

`schedule-manager` still carries a dead clause here (`"uq_users_username" in
str(exc)`) that can never match, because the name it looks for was never
generated. The only branch doing any work is the `"unique" in str(exc).lower()`
one. Do not copy that line.

## PostgreSQL Features Used

- `JSONB` for flexible array data (`tags`, and the `point_list` derived field)
- `TIMESTAMPTZ` for timezone-aware timestamps
- `ILIKE` for case-insensitive and pinyin search
- `SERIAL` for the surrogate primary keys (`cm_contacts`, `cm_contact_points`,
  and the identity library's `users` / `password_auths` / `local_tokens`;
  sequences are named after the table, so they are namespaced by the schema too)
- `TEXT` for the row owner (`user_id`) — an opaque key in both identity modes,
  written by the application rather than generated by a sequence
