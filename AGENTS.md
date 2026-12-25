# Contact Manager

Address book management exposing MCP tools and CLI commands for LLM tool calling.
Multi-user: every request carries a bearer token, and every read is scoped to the
user that token resolves to.  One codebase serves two identity modes — the
application's own tokens (*standalone*) or a shared OAuth 2.1 issuer (*console*)
— and the row owner is the same opaque text key either way.

## Tech Stack

- Python 3.12+
- `rhosocial-activerecord` ORM (ActiveRecord pattern)
- `rhosocial-activerecord-postgres` (PostgreSQL backend via psycopg3)
- `mcp[cli]` v2 (MCPServer) — Streamable HTTP transport
- `rhosocial-agentplane[mcp]` — identity kernel (JWKS verifier) and MCP assembly
  (`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM)
- `pypinyin` — pinyin transliteration, computed in Python and stored (no Postgres
  extension, so search stays a plain ILIKE)

## Architecture

```
src/contact_manager/
├── config.py       # DB + server + identity configuration (env vars, .env fallback)
├── tables.py       # every table and index name, the `cm_` prefix lives here
├── db.py           # shared backend wiring — see the note below
├── errors.py       # Unauthenticated / AccountClosed / UsernameTaken / ConfigurationError
├── identity.py     # current_user_id(): the only place identity is read (a text key)
├── credentials.py  # the one credential source: cm_api_tokens (local) or JWKS (agentplane)
├── auth.py         # which scope each tool needs (MCP_TOOL_SCOPES)
├── models/         # ActiveRecord models
│   ├── base.py     # UserScopedQuery / UserOwnedMixin / JsonbListMixin
│   ├── user.py     # User + UserAccountMixin (standalone mode's directory)
│   ├── token.py    # ApiToken + ApiTokenScope (standalone mode's credentials)
│   ├── contact.py  # Contact
│   └── contact_point.py  # ContactPoint
├── schema/         # PostgreSQL DDL as named queries (IF NOT EXISTS; no migrations)
│   ├── _column.py  # ColumnClauses / StatementClauses builders
│   ├── queries.py  # one named expression per statement (CLI-executable)
│   ├── migrations.py # CreateSchema: applies them in order
│   └── __init__.py # ordering metadata + programmatic apply for tests
├── vcard/          # RFC 6350 import/export: text codec, property/card, mapper, service
├── manifest.py     # AppManifest published at /.well-known/agent-app.json
├── mcp_server.py   # Streamable HTTP MCP server (agentplane assembly + tools)
├── cli.py          # CLI entry point (standalone mode only)
└── setup_db.py     # schema bootstrap
```

## Identity modes

One deployment selects exactly one system with `RHOSOCIAL_CONTACT_IDENTITY_SYSTEM`; the
rest of that block is only read by the mode that uses it.  Supplying the other
mode's coordinates is a startup error, never something to ignore.

| | `local` (standalone) | `agentplane` (console) |
|---|---|---|
| Credential | opaque token in `cm_api_tokens` | Keycloak JWT, verified locally |
| Verifier | `ApiTokenCredentialSource` | `AsyncJwksCache` + `JwtTokenVerifier` |
| Row owner (`user_id`) | locally generated UUID | the token's `sub` |
| Local `cm_users` / `cm_api_tokens` on the request path | required | **not used** |
| CLI (`contact-manager`, `user`, `token`) | available | refused (no local account row) |

Canonical environment names (prefix changes between applications, nothing else):

```
RHOSOCIAL_CONTACT_IDENTITY_SYSTEM=local|agentplane
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER=…                      # agentplane, required
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_AUDIENCE=contact              # default: contact
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_JWKS_URI=…                    # default: issuer + /protocol/openid-connect/certs
RHOSOCIAL_CONTACT_IDENTITY_RESOURCE=https://host/mcp           # default: RHOSOCIAL_CONTACT_PUBLIC_URL + /mcp
RHOSOCIAL_CONTACT_PUBLIC_URL=https://host
```

The pre-brand `CONTACT_<FIELD>` names are accepted as aliases for one release:
the branded name wins when both are set, and a read alias is logged.

## Hard rules

These are load-bearing. Changing one without reading the reasoning can open a
cross-user data leak.

1. **Identity is never a tool or command argument.** No `user_id` parameter
   anywhere. It comes from the bearer token, resolved at the start of each
   operation, and it is the **same opaque text key in both identity modes**
   (a local UUID in standalone, the token's `sub` in console). There is **no
   projection table** mapping a `sub` onto a local row.

2. **No MCP tool may enumerate across users.** `User` and `ApiToken` are
   deliberately *not* user-scoped models, because management commands need
   cross-user reads. Exposing them as tools would be a full user dump. The same
   applies to `Contact.unscoped()` and `ContactPoint.unscoped()`.

3. **Do not query `cm_contacts`, `cm_contact_points`, `cm_users`, `cm_api_tokens`
   or `cm_api_token_scopes` with `CTEQuery`, `SetOperationQuery` or
   `backend.execute`.** Those bypass `Model.query()` and are the only path that
   can miss the user filter. There is no hand-written SQL in the application at
   all — the schema is assembled in `schema/` — so this rule has nothing to route
   around.

4. **The MCP assembly is agentplane's `build_mcp_app`, and scopes are enforced
   per tool.** `MCPServer(auth=auth_settings(issuer, resource),
   token_verifier=<the one source>)` plus `build_mcp_app(server,
   config=ServiceConfig(...), verifier=<the same source>, resolve_projection=False,
   transport_security=...)`. The RFC 9728 document, the per-tool 403 with its
   `scope=` challenge and the request-body cap all come from that assembly — do
   not hand-write a second gate, and do not set `AuthSettings.required_scopes`
   (the SDK's requirement is all-or-nothing, which would lock a read-only token
   out of reads too). The tool map is `auth.MCP_TOOL_SCOPES`; `whoami` is
   declared as needing `NO_SCOPE` because an unlisted name is refused.

   A credential that does not resolve is passed through untouched so the SDK owns
   every 401. The scope vocabulary is defined **once**, in `models/user.py`, and
   every scope is namespaced `<app_id>.<resource>:<action>` where `APP_ID` is
   the stable identity the manifest publishes.

   "Cannot be resolved" has to mean *any* failure to resolve, not just the
   domain errors, and whatever resolves it (the local table or the JWKS
   verifier) fails closed with the cause logged.

5. **`cm_api_tokens` stores only a SHA-256 digest.** There is no plaintext column
   and none may be added. Tokens are 256-bit random secrets, so a slow password
   hash buys nothing; if a token is ever given a low entropy, revisit that. The
   table exists for standalone mode only.

6. **Use `db.create_pool()` and `db.connection()`, not `Model.configure()`.**
   `Model.configure()` is per-class and opens a separate connection for each
   model it is called on, so a transaction opened through one model does not
   cover statements issued through another. A single shared connection is not the
   answer either — concurrent requests would interleave on it. The pool
   publishes the backend on a ContextVar that `Model.backend()` reads before
   `__backend__`, so every model resolves to the same connection inside the
   context while different tasks get different connections.

7. **Management commands need no token.** `user open` provisions the first
   token, so requiring one would be circular. `user` and `token` are authorised
   by local access — whoever can run the process already holds the database
   credentials in its environment. They must never be exposed over the network,
   and they belong to standalone mode: in console mode the CLI refuses to run
   rather than read a directory the deployment does not keep.

8. **Tokens are opaque only in standalone mode.** A locally issued token is
   bound to this service by construction, so there is no `aud` confusion and
   revocation is immediate. Console mode replaces it with a short-lived JWT
   verified against the issuer's JWKS (asymmetric algorithms only, no `HS*`),
   with `aud` compared exactly to `RHOSOCIAL_CONTACT_IDENTITY_OAUTH_AUDIENCE` and no
   request-path round trip to the issuer.

9. **Resolve the `Contact` before writing a `ContactPoint`.** `UserOwnedMixin`
   forces `user_id` on every write but says nothing about `contact_id`. Writing
   the caller's `contact_id` straight into the model lets anyone create a row
   reading `user_id = <attacker>, contact_id = <victim>`. Nothing leaks — the
   victim's point query filters on their own `user_id`, so the row is invisible
   to them — but it pollutes the victim's contact, and every later query that
   aggregates by `contact_id` has to defend against it. So: `Contact.find_one(id)`
   first, `NOT_FOUND` if absent, then assign `point.contact_id = contact.id`.

10. **Read `contact_points` only through a `Contact`.** `ContactPoint` is itself
    `UserScopedQuery`, which is a second independent barrier, but the soft-delete
    filter lives on the *contact*. Loading points directly from a
    `contact_id` would leave a deleted contact's phone numbers still enumerable.
    Every read path loads the contact first; that also makes rule 9 fall out for
    free.

11. **Stay inside the `cm_` namespace.** contact-manager and schedule-manager
    may share one database and one schema. They are separate services with
    separate accounts: in standalone mode a contact-manager token cannot
    authenticate against schedule-manager, because `User.resolve_token` only
    ever reads `cm_api_tokens`; in console mode the two are separated by the
    token's `aud`. That isolation is a property of the *table names*, so a
    single JOIN or subquery reaching into another service's tables would void it
    — `UserScopedQuery` knows how to filter `user_id` and has no idea another
    service owns the rows on the other end. Every name comes from `tables.py`;
    none is written out in a model or a DDL module.

12. **Do not add a uniqueness constraint to `contacts`.** Two people called 张伟
    is a real and common case, and a `UNIQUE` on `name_normalized` (or on
    `name_normalized, company`) would put legitimate data outside the database.
    Near-duplicate detection is a *response field* — `create_contact` searches
    first and returns `possible_duplicates` for the caller to act on — not a
    constraint. The lookup runs *after* the insert and excludes the row it just
    wrote, so a new contact is never reported as a duplicate of itself.

13. **`user_id` carries no foreign key.** `cm_contacts.user_id` and
   `cm_contact_points.user_id` are `TEXT` with no `REFERENCES cm_users(id)`.
    A foreign key would force a console deployment to keep a local account row
    for every Keycloak subject just to satisfy the constraint — a projection
    table in disguise. The owned tables are scoped by `UserScopedQuery` and
    written by `UserOwnedMixin`; those two are the only seams.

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
- **`AuthSettings.validate_token_resource` is `False` because `auth_settings` says
  so.** agentplane's helper sets it deliberately: its verifier already checked
  `aud` exactly (agentplane mode) or there is no audience at all (local mode),
  and the SDK's hierarchical comparison would only widen what has already been
  narrowed. `required_scopes` is also left empty there — the SDK's requirement is
  all-or-nothing — and the per-tool check lives in `ScopeEnforcement`.

## Rules

See `.claude/rules/` for detailed conventions:
- `project-overview.md` — architecture and purpose
- `code-style.md` — Python coding conventions
- `database-conventions.md` — model and DDL patterns, JSONB, derived fields
- `logging.md` — why the ORM's log silencing needs four separate workarounds
- `testing.md` — test framework and patterns
