# Contact Manager

Address book management exposing MCP tools and CLI commands for LLM tool calling.
Multi-user: every request carries a bearer token, and every read is scoped to the
user that token resolves to.  One codebase serves two identity modes — the
deployment's own accounts and tokens (*standalone*) or a shared OAuth 2.1 issuer
(*console*) — and the row owner is the same opaque text key either way.

**The identity model is `rhosocial.user`'s, not this project's.**  `users`,
`user_infos` (username/status), `password_auths` and `local_tokens` are the
library's tables, models and named queries; this service provisions them with its
deployment schema and verifies credentials through the library's verifiers.  What
this project owns is the address book, the schema ordering, and the two deployment
assemblies.

## Tech Stack

- Python 3.12+
- `rhosocial-activerecord` ORM (ActiveRecord pattern)
- `rhosocial-activerecord-postgres` (PostgreSQL backend via psycopg3)
- `mcp[cli]` v2 (MCPServer) — Streamable HTTP transport
- `rhosocial-agentplane[mcp]` — identity kernel (JWKS verifier) and MCP assembly
  (`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM)
- `rhosocial-user[web]` — account store, password credentials, opaque local
  tokens, and the mountable sign-in surface (`LocalLoginSurface`)
- `rhosocial-webui` — the shared design system the sign-in page's styles come from
- `pypinyin` — pinyin transliteration, computed in Python and stored (no Postgres
  extension, so search stays a plain ILIKE)

## Architecture

```
src/contact_manager/
├── config.py       # DB (incl. schema) + server + identity + standalone sign-in configuration
├── scopes.py       # APP_ID and the scope vocabulary (manifest, gate, token issuer)
├── tables.py       # this service's table and index names, the `cm_` prefix lives here
├── db.py           # shared backend wiring: request_scope / connection / transaction
├── errors.py       # Unauthenticated / ConfigurationError
├── identity.py     # current_user_id(): the only place identity is read (a text key)
├── credentials.py  # console JWKS verifier + ScopedVerifier (connection scope + SDK projection)
├── standalone.py   # login surface + session + local tokens (StandaloneIdentity, composed ASGI)
├── auth.py         # which scope each tool needs (MCP_TOOL_SCOPES)
├── models/         # base.py / contact.py / contact_point.py, plus the library models it binds
│   └── impl/postgres/  # schema.py (SchemaStatements: library queries + own queries), migration.py
├── templates/      # base.html — the shell the library's login page extends (six languages, RTL)
├── vcard/          # RFC 6350 import/export: text codec, property/card, mapper, service
├── manifest.py     # AppManifest published at /.well-known/agent-app.json
├── mcp_server.py   # Streamable HTTP MCP server (agentplane assembly + tools)
├── cli.py          # CLI entry point (standalone mode only)
└── setup_db.py     # schema and table bootstrap
```

## Identity modes

One deployment selects exactly one system with `RHOSOCIAL_CONTACT_IDENTITY_SYSTEM`; the
rest of that block is only read by the mode that uses it.  Supplying the other
mode's coordinates is a startup error, never something to ignore.

| | `local` (standalone) | `agentplane` (console) |
|---|---|---|
| Credential | opaque token in `local_tokens` | Keycloak JWT, verified locally |
| Verifier | `rhosocial.user`'s `AsyncLocalTokenVerifier` | `AsyncJwksCache` + `JwtTokenVerifier` |
| Browser sign-in | `LocalLoginSurface` mounted on this origin (username + password, host-only cookie) | none (people sign in at the issuer) |
| Row owner (`user_id`) | the local user id, written as text | the token's `sub` |
| Local identity tables | required, created in the deployment's schema | **not constructed** |
| CLI (`contact-manager`, `user`, `token`) | available | refused (no local account row) |
| PRM (`/.well-known/oauth-protected-resource`) | 404 | 200 (issuer, `jwks_uri`, full vocabulary) |

Canonical environment names (prefix changes between applications, nothing else):

```
RHOSOCIAL_CONTACT_IDENTITY_SYSTEM=local|agentplane
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_ISSUER=…                      # agentplane, required
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_AUDIENCE=contact              # default: contact
RHOSOCIAL_CONTACT_IDENTITY_OAUTH_JWKS_URI=…                    # default: issuer + /protocol/openid-connect/certs
RHOSOCIAL_CONTACT_IDENTITY_RESOURCE=https://host/mcp           # default: RHOSOCIAL_CONTACT_PUBLIC_URL + /mcp
RHOSOCIAL_CONTACT_PUBLIC_URL=https://host
RHOSOCIAL_CONTACT_DB_SCHEMA=cm                                 # default: cm
RHOSOCIAL_CONTACT_WEB_SESSION_SECRET=…                         # local only, required
```

The pre-brand `CONTACT_<FIELD>` names are accepted as aliases for one release:
the branded name wins when both are set, and a read alias is logged.

## Identity provider and dependency direction

Identity is a framework capability, not a per-application assembly:
`python-agentplane` owns the `IdentityProvider` interface and both full
implementations (`ConsoleIdentityProvider` / `LocalIdentityProvider`) as library
classes that never import `agentplane_console`.  This repository still runs its
own thin seams (`credentials.py`, `standalone.py`); until the provider is
imported they must keep the same boundaries — exactly one assembly selects a
mode, nothing below it branches on `if mode == ...`, and the request path never
calls the console or the issuer.

The dependency direction is one-way:

```
rhosocial.user (library; imports neither the framework nor any application)
        ↑ optional extra: agentplane[local-identity]
python-agentplane (framework library + console application)
        ↑
this application (and the other domain applications)
```

`rhosocial.user` is the account store this service's *local* mode is built on and
is currently declared directly.  When the provider lands it moves behind
agentplane's `local-identity` extra and this project stops declaring it;
`rhosocial.agentplane_console` is never imported here.

### Dependency sources

Every sibling in `pyproject.toml` is a `git+https` direct reference to the branch
it is developed on — `python-activerecord` and `python-activerecord-postgres` at
`feature/backend-suggestions`, `python-agentplane` at `main`, `python-user` and
`agentplane-webui` at `main` — never a bare package name and never a local path.
`python-user` and `agentplane-webui` are private, so an installer must authorise
the clone before it installs, with the rewrite the sibling repositories' workflows
use:

```bash
git config --global url."https://x-access-token:${TOKEN}@github.com/".insteadOf "https://github.com/"
```

This repository has no CI workflow yet: when one is added it authorises siblings
that way and installs with `pip install -e ".[dev]"`, rather than checking a
sibling out by path.  The read-token secret lives in the workflow that is created,
not in a second dependency list.

## Hard rules

These are load-bearing. Changing one without reading the reasoning can open a
cross-user data leak.

1. **Identity is never a tool or command argument.** No `user_id` parameter
   anywhere. It comes from the verified credential, resolved at the start of each
   operation, and it is the **same opaque text key in both identity modes**
   (the local `users.id` as text in standalone, the token's `sub` in console).
   There is **no projection table** mapping a `sub` onto a local row.

2. **Do not re-declare the identity tables.** `users`, `user_infos`,
   `password_auths` and `local_tokens` belong to `rhosocial.user`: their models,
   their DDL and their helpers are the library's. This project imports the
   modules (which registers the sources) and applies the library's named queries
   with its schema. A second declaration would drift from the verifiers that
   read the rows.

3. **No MCP tool may enumerate across users.** `Contact.unscoped()` and
   `ContactPoint.unscoped()` are management-plane only; exposing them as tools
   would be an address-book dump. The identity tables are not reachable from a
   tool at all.

4. **Do not query `cm_contacts` or `cm_contact_points` with `CTEQuery` /
   `SetOperationQuery` / `backend.execute`.** Those bypass `Model.query()` and are
   the only path that can miss the user filter. There is no hand-written SQL in
   the application — the schema is assembled in `models/impl/postgres/schema.py`
   — so this rule has nothing to route around.

5. **The MCP assembly is agentplane's `build_mcp_app`, and scopes are enforced
   per tool.** `MCPServer(auth=auth_settings(issuer, resource),
   token_verifier=<the one verifier>)` plus `build_mcp_app(server,
   config=ServiceConfig(...), verifier=<the same object>, resolve_projection=False,
   transport_security=...)`. The RFC 9728 document, the per-tool 403 with its
   `scope=` challenge and the request-body cap all come from that assembly — do
   not hand-write a second gate, and do not set `AuthSettings.required_scopes`
   (the SDK's requirement is all-or-nothing, which would lock a read-only token
   out of reads too). The tool map is `auth.MCP_TOOL_SCOPES`; `whoami` is
   declared as needing `NO_SCOPE` because an unlisted name is refused.

   A credential that does not resolve is passed through untouched so the SDK owns
   every 401. The scope vocabulary is defined **once**, in `scopes.py`, and every
   scope is namespaced `<app_id>.<resource>:<action>` where `APP_ID` is the stable
   identity the manifest publishes.

6. **`ScopedVerifier` resolves nothing; it only opens a connection scope.**  The
   standalone credential check is the library's `AsyncLocalTokenVerifier`, and
   `ScopedVerifier` adds exactly two things: `db.request_scope` around the lookup
   (the assembly resolves credentials *outside* the request middleware) and
   agentplane's `resolve_for_sdk` projection. A wrapper that looked up digests
   itself would be the copy that forgets `revoked_at` — a full authentication
   bypass rather than a bug someone notices.

7. **Use `db.request_scope()` on a server path and `db.connection()` only for a
   one-shot process.** `Model.configure()` is per-class and opens a separate
   connection for each model; a single shared connection would interleave
   concurrent requests. `request_scope` uses the pool's per-task ContextVar and
   must be used under concurrency; `connection` additionally writes
   `Model.__backend__`, which is process-wide, and is therefore for the CLI and
   for tests.

8. **Management commands need no token, and delegate to the library.** `user
   create` needs no credential to create the first account, so requiring one
   would be circular; the commands are authorised by local access. They are
   `create_user_async` + `set_password_async`, `AsyncProfileRecord.update`,
   `AsyncLocalTokenIssuer.issue` / `.revoke`, and `AsyncUserInfo` queries — not a
   second account implementation. They must never be exposed over the network,
   and they belong to standalone mode: in console mode the CLI refuses to run
   rather than read an account store the deployment does not keep.

9. **The browser session and the MCP token are different credentials.** A signed
   session cookie is only verified by `AsyncLocalSessionVerifier` for this
   origin's pages; an opaque token is only verified by
   `AsyncLocalTokenVerifier` for MCP. Neither is accepted in place of the other.
   Both re-read the account row on every verification, so a disabled account,
   a rotated password (`session_epoch`) and a revoked token take effect on the
   next request.

10. **Tokens are opaque only in standalone mode.** A locally issued token is
    bound to this service by construction, so there is no `aud` confusion and
    revocation is immediate. Console mode replaces it with a short-lived JWT
    verified against the issuer's JWKS (asymmetric algorithms only, no `HS*`),
    with `aud` compared exactly to `RHOSOCIAL_CONTACT_IDENTITY_OAUTH_AUDIENCE` and no
    request-path round trip to the issuer.

11. **Resolve the `Contact` before writing a `ContactPoint`.** `UserOwnedMixin`
    forces `user_id` on every write but says nothing about `contact_id`. Writing
    the caller's `contact_id` straight into the model lets anyone create a row
    reading `user_id = <attacker>, contact_id = <victim>`. Nothing leaks — the
    victim's point query filters on their own `user_id`, so the row is invisible
    to them — but it pollutes the victim's contact, and every later query that
    aggregates by `contact_id` has to defend against it. So: `Contact.find_one(id)`
    first, `NOT_FOUND` if absent, then assign `point.contact_id = contact.id`.

12. **Read `contact_points` only through a `Contact`.** `ContactPoint` is itself
    `UserScopedQuery`, which is a second independent barrier, but the soft-delete
    filter lives on the *contact*. Loading points directly from a
    `contact_id` would leave a deleted contact's phone numbers still enumerable.
    Every read path loads the contact first; that also makes rule 11 fall out for
    free.

13. **Stay inside this deployment's schema.** Each application owns one schema
    (`RHOSOCIAL_CONTACT_DB_SCHEMA`, default `cm`). The identity tables live there
    too, under their library names; this service's own tables keep their historical
    `cm_` prefix. Index names are schema-global in PostgreSQL, so every index this
    service declares carries the prefix, while a constraint may stay anonymous for
    the server to name. A JOIN or subquery reaching into another application's
    schema would void the isolation — `UserScopedQuery` knows how to filter
    `user_id` and has no idea another application owns the rows on the other end.
    Every name comes from `tables.py`; none is written out in a model or a DDL module.

14. **Do not add a uniqueness constraint to `contacts`.** Two people called 张伟
    is a real and common case, and a `UNIQUE` on `name_normalized` (or on
    `name_normalized, company`) would put legitimate data outside the database.
    Near-duplicate detection is a *response field* — `create_contact` searches
    first and returns `possible_duplicates` for the caller to act on — not a
    constraint. The lookup runs *after* the insert and excludes the row it just
    wrote, so a new contact is never reported as a duplicate of itself.

15. **`user_id` carries no foreign key.** `cm_contacts.user_id` and
    `cm_contact_points.user_id` are `TEXT` with no `REFERENCES users(id)`.
    A foreign key would force a console deployment to keep a local account row
    for every Keycloak subject just to satisfy the constraint — a projection
    table in disguise. The owned tables are scoped by `UserScopedQuery` and
    written by `UserOwnedMixin`; those two are the only seams.

16. **A console deployment builds no local identity.** The local stack
    (`standalone.py`, the login surface, `AsyncUserAccountSource`,
    `AsyncLocalTokenVerifier`) is imported only on the `local` branch of
    `_Assembly`. An `agentplane` process that constructed it would read an account
    store the deployment does not keep, and would mount a sign-in page nobody can
    use.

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
  the user filter and rule 4 is not engaged.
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
- **Same-name detection is a hint, not a constraint.** See rule 14. It excludes
  the contact just created, because the lookup happens after the insert.
- **A standalone session is a signed cookie, not a server-side store.** The library
  codec carries `sub` / `issued_at` / `expires_at` / `session_epoch`; every
  verification re-reads the account row, so a password rotation or a disable
  invalidates outstanding cookies. Host-only by construction: there is no
  `Domain=` value, because each application serves its sign-in on its own origin.
- **`AuthSettings.validate_token_resource` is `False` because `auth_settings` says
  so.** agentplane's helper sets it deliberately: its verifier already checked
  `aud` exactly (agentplane mode) or there is no audience at all (local mode),
  and the SDK's hierarchical comparison would only widen what has already been
  narrowed. `required_scopes` is also left empty there — the SDK's requirement is
  all-or-nothing — and the per-tool check lives in `ScopeEnforcement`.

## Permission declaration

This service defines two scopes (`contact.contacts:read` / `contact.contacts:write`)
over thirteen tools, so it owes both halves of the declaration.

- **Machine-readable** is `AppManifest.permissions`, generated from `SCOPES` with
  labels from `PERMISSION_LABELS` and published at `/.well-known/agent-app.json`.
  A scope added to `SCOPES` without a label still publishes, but as a bare name
  (`permission_label` falls back to the scope itself), and no test fails today —
  the label-coverage guard belongs with the work below.
- **Human-readable** needs a management surface (`/admin/permissions`). This
  deployment has none: the only browser surface is the library's sign-in page, and
  there is no page catalogue to render from. A page invented now would have to
  invent its own strings and its own authorization story, so the half is not built.
  The inventory and the exact shape it must take are recorded in
  `.claude/plan/2026-12-26/permission-declaration.md` (local, untracked).

When it lands, the requirements are the same ones the manifest already follows:
the page reads from `scopes.SCOPES` and `auth.MCP_TOOL_SCOPES`, never from a second
list; each scope states what it allows, its suggested holder, its risk and where it
is enforced; related systems come from the identity block and are omitted when
absent; other applications appear only as a deployment-provided read-only
projection, otherwise the page says this application does not enumerate the
deployment. A guard test asserts that every scope is declared, every tool maps to a
declared scope, every scope has a label in the six languages, and no declaration is
an orphan; the page itself is verified by static render (six languages, RTL), not by
signing in.

## Rules

See `.claude/rules/` for detailed conventions:
- `project-overview.md` — architecture and purpose
- `code-style.md` — Python coding conventions
- `database-conventions.md` — model and DDL patterns, JSONB, derived fields
- `logging.md` — why the ORM's log silencing needs four separate workarounds
- `testing.md` — test framework and patterns
