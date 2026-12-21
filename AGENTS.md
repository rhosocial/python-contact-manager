# Contact Manager

Address book management exposing MCP tools and CLI commands for LLM tool calling.
Multi-user: every request carries a bearer token, and every read is scoped to the
user that token resolves to.

## Tech Stack

- Python 3.12+
- `rhosocial-activerecord` ORM (ActiveRecord pattern)
- `rhosocial-activerecord-postgres` (PostgreSQL backend via psycopg3)
- `mcp[cli]` v2 (MCPServer) — Streamable HTTP transport
- `pypinyin` — pinyin transliteration, computed in Python and stored (no Postgres
  extension, so search stays a plain ILIKE)

## Architecture

```
src/contact_manager/
├── config.py       # DB, identity DB, server and token configuration (env vars, .env fallback)
├── tables.py       # every domain table and index name, the `cm_` prefix lives here
├── db.py           # two pools: this service's tables and the identity application's
├── errors.py       # domain exceptions
├── identity.py     # current_subject(): the only place identity is read
├── auth.py         # per-tool scope table + one-resolution-per-request memo
├── credentials.py  # credential source for the selected identity system
├── scopes.py       # the closed scope vocabulary, defined once
├── models/         # ActiveRecord models
│   ├── base.py     # UserScopedQuery / UserOwnedMixin / JsonbListMixin
│   ├── contact.py  # Contact
│   └── contact_point.py  # ContactPoint
├── schema/         # hand-written PostgreSQL DDL (IF NOT EXISTS; no migrations)
│   ├── _column.py  # column() / create_index() helpers
│   ├── contacts.py  contact_points.py
│   └── __init__.py # create_all() / drop_all()
├── vcard/          # RFC 6350 import/export: text codec, property/card, mapper, service
├── manifest.py     # AppManifest published at /.well-known/agent-app.json
├── mcp_server.py   # Streamable HTTP MCP server
├── cli.py          # CLI entry point
└── setup_db.py     # schema bootstrap
```

The identity tables (users, credentials, access tokens) belong to the identity
application and are created by its own migrations. This service connects to the
identity database read-only and never creates, migrates or writes those tables.

## Hard rules

These are load-bearing. Changing one without reading the reasoning can open a
cross-user data leak.

1. **Identity is never a tool or command argument.** No `user_id` parameter
   anywhere. It comes from the bearer token, resolved at the start of each
   operation.

2. **No MCP tool may enumerate across users.** The identity application's
   account and token models are deliberately *not* user-scoped, because its own
   management commands need cross-user reads. They must never be exposed as
   tools here. The same applies to `Contact.unscoped()` and
   `ContactPoint.unscoped()`.

3. **Do not query `cm_contacts` or `cm_contact_points` with `CTEQuery`,
   `SetOperationQuery` or `backend.execute`.** Those bypass `Model.query()` and
   are the only path that can miss the user filter. Identity tables are read
   only through the identity application's credential helper, never by ad-hoc
   SQL.

4. **Scopes are enforced per tool, not globally.** `AuthSettings.required_scopes`
   is deliberately empty -- the SDK's requirement is all-or-nothing, which would
   lock a read-only token out of reads too. The check lives in
   `_ScopeEnforcement` at the ASGI layer, because only there can a 403 be
   produced; a `ServerMiddleware` would surface as a JSON-RPC error under a 200.
   A token that cannot be resolved is passed through untouched so the SDK owns
   every 401. The scope vocabulary is defined **once**, in `scopes.py`, and
   every scope is namespaced `<app_id>.<resource>:<action>` where `APP_ID` is
   the stable identity the manifest publishes.

   "Cannot be resolved" has to mean *any* failure to resolve, not just the
   domain errors. Both places that look a token up -- the scope gate and
   `SdkTokenVerifier` -- catch broadly, because neither can express the
   difference between "this credential is bad" and "the lookup did not complete".
   A `DatabaseError` escaping either one turns an outage into an unhandled 500
   on every request, and the caller cannot tell it from a credential problem.
   Both log the real cause and then fail closed.

5. **This service stores no credential.** Accounts, password hashes, sessions and
   access-token digests belong to the identity application. Do not add a user,
   password or token column here.

6. **Use `db.create_pool()` / `db.connection()` for domain data and
   `db.create_identity_pool()` / `db.identity_connection()` for identity reads,
   not `Model.configure()`.** `Model.configure()` is per-class and opens a
   separate connection for each model it is called on, so a transaction opened
   through one model does not cover statements issued through another. A single
   shared connection is not the answer either -- concurrent requests would
   interleave on it. The pool publishes the backend on a ContextVar that
   `Model.backend()` reads before `__backend__`.

7. **Account and token management is the identity application's job.** Use
   `rar-user` against the identity database; this CLI only authenticates a
   caller and manages that caller's contacts.

8. **The identity system is chosen at deployment.** `CONTACT_IDENTITY_SYSTEM`
   is `local` (opaque access tokens) or `agentplane` (Keycloak JWTs); never a
   per-request header or argument, and never a second user store.

9. **Resolve the `Contact` before writing a `ContactPoint`.** `UserOwnedMixin`
   forces `user_id` on every write but says nothing about `contact_id`. Writing
   the caller's `contact_id` straight into the model lets anyone create a row
   reading `user_id = <attacker>, contact_id = <victim>`. Nothing leaks -- the
   victim's point query filters on their own `user_id`, so the row is invisible
   to them -- but it pollutes the victim's contact, and every later query that
   aggregates by `contact_id` has to defend against it. So: `Contact.find_one(id)`
   first, `NOT_FOUND` if absent, then assign `point.contact_id = contact.id`.

10. **Read `contact_points` only through a `Contact`.** `ContactPoint` is itself
    `UserScopedQuery`, which is a second independent barrier, but the soft-delete
    filter lives on the *contact*. Loading points directly from a
    `contact_id` would leave a deleted contact's phone numbers still enumerable.
    Every read path loads the contact first; that also makes rule 9 fall out for
    free.

11. **Every table this service owns stays inside the `cm_` namespace.**
    Accounts are shared across applications now, but domain rows are not:
    `UserScopedQuery` only knows how to filter `user_id`, and a JOIN into
    another application's tables would mix two ownership models. Every name
    comes from `tables.py`; none is written out in a model or a DDL module.

12. **Do not add a uniqueness constraint to `contacts`.** Two people called Zhang
    Wei is a real and common case, and a `UNIQUE` on `name_normalized` (or on
    `name_normalized, company`) would put legitimate data outside the database.
    Near-duplicate detection is a *response field* -- `create_contact` searches
    first and returns `possible_duplicates` for the caller to act on -- not a
    constraint. The lookup runs *after* the insert and excludes the row it just
    wrote, so a new contact is never reported as a duplicate of itself.

## Domain decisions

Not invariants; these are choices with reasons, recorded so they are not
re-litigated by accident.

- **Multi-valued contact details.** A person has several phone numbers, several
  emails, and a postal address, so those live in `cm_contact_points` (one row per
  value, with a `kind`) rather than in columns on `cm_contacts`. This is the
  vCard `TEL` / `EMAIL` / `IMPP` / `ADR` shape: RFC 6350 models each as a
  repeatable property, not a fixed field.
- **No `cm_contact_groups` table.** RFC 6350's `CATEGORIES` (§6.7.1) is a
  comma-separated multi-value *property* on the card, which is exactly what
  `cm_contacts.tags` (JSONB) already is. RFC 6350's other group concept,
  `KIND:group` + `MEMBER` (§6.1.4, §6.6.5), is a group *being an entity* with
  its own TEL and EMAIL — a mailing list, not a folder to file people into. Revisit
  if you need group renames that propagate, member listings, or per-group counts.
- **Pinyin is stored, not computed in SQL.** `cm_contacts.name_pinyin` holds the
  full transliteration and the initials (`zhangsan zs`), written by
  `prepare_save_data` alongside the name. That keeps search a plain ILIKE with no
  `pg_trgm` and no `CREATE EXTENSION`, which the ORM cannot express anyway. The
  side effect is that a rename cannot leave a stale index column behind, because
  the two are written in the same hook.
- **Cross-field search is two statements, never a join.** The ORM has no
  `distinct()` on a query — `is_distinct` only reaches aggregate function
  expressions — so an `INNER JOIN cm_contact_points` would return one row per
  matching point, and both `total` and the page would be wrong. `Contact.search`
  resolves matching `contact_id`s first, then queries contacts with
  `id in_(...)`. Two statements, both through `Model.query()`, so both carry
  the user filter and rule 3 is not engaged.
- **`in_([])` is a syntax error, not an empty result.** It renders
  `WHERE "id" IN ()`, which PostgreSQL rejects. `Contact.search` must therefore
  short-circuit in Python when the first step matched nothing — which is the
  common case for a term that only appears in a phone number, so it is not an
  edge case.
- **No `pg_trgm`.** `%keyword%` cannot use a btree index, but a single user's
  address book is hundreds to low thousands of rows, where the sequential scan is
  sub-millisecond. The trigger to revisit: measured p95 above 50 ms, or more than
  50 000 points for one user. The recipe is already written down and was verified
  to work — see `.claude/rules/database-conventions.md`.
- **Same-name detection is a hint, not a constraint.** See rule 12. It excludes
  the contact just created, because the lookup happens after the insert.
- **`AuthSettings.validate_token_resource` is set to `False` deliberately.**
  In the `local` identity system the bearer token is opaque and carries no
  audience claim, so the credential source is the whole check. In the
  `agentplane` system the verifier owns issuer/audience validation. The SDK
  otherwise warns on every construction and will default this to `True` in 3.0.

## Rules

See `.claude/rules/` for detailed conventions:
- `project-overview.md` — architecture and purpose
- `code-style.md` — Python coding conventions
- `database-conventions.md` — model and DDL patterns, JSONB, derived fields
- `logging.md` — why the ORM's log silencing needs four separate workarounds
- `testing.md` — test framework and patterns
