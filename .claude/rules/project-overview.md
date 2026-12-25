# Project Overview

## Purpose

An address book that exposes its functionality through:

1. **MCP tools over Streamable HTTP** — for LLM tool calling via the official
   `mcp` Python SDK, authenticated with a bearer token
2. **CLI commands** — same token, presented with `--token` / `RHOSOCIAL_CONTACT_TOKEN`

Both surfaces share one scoping mechanism (`UserScopedQuery`) and one credential
check per identity mode, so a token behaves identically on either surface.

## Core Concepts

- **Contact** — a person: name, company, title, department, birthday, note,
  favourite flag, tags. Soft-deleted via `deleted_at`, never hard-deleted.
- **ContactPoint** — one way to reach a contact: `(kind, value, label,
  is_primary)`. Several per contact. `kind` is a closed vocabulary: `mobile`,
  `phone`, `fax`, `email`, `im`, `website`, `address`, `other`. Hard-deleted,
  because a point is a child collection with no independent meaning — the same
  argument that puts a child collection in the identity library on
  `ON DELETE CASCADE`.
- **User / UserInfo** — the account and its profile, owned by `rhosocial.user`:
  `users.id` is an integer and `user_infos.status` (`active` / `disabled`) is the
  column every verifier re-reads.
- **PasswordAuth** — the account's scrypt credential; rotation appends a new row,
  deactivates the old one and moves `users.session_epoch`.
- **LocalToken** — one opaque MCP credential, stored as its SHA-256 digest and
  invalidated by `revoked_at` or `expires_at`; standalone mode only.
- PostgreSQL with JSONB for `tags`; `TIMESTAMPTZ` throughout; `ILIKE` for search
- Scope vocabulary is closed: `contact.contacts:read`, `contact.contacts:write`.
  Only two, and deliberately not a third for points — a token that may edit a
  contact must be able to edit its phone numbers, and splitting that produces a
  state where a contact is editable but its details are not. The `contact.`
  prefix is the manifest's `app_id` (`contact_manager/scopes.py`), so the
  namespace the console grants is the one the tools are gated by.

## Identity

Every operation resolves a credential to exactly one row-owner key before touching
data. The key is **text** in both deployment modes — the caller's opaque
identity, never an integer and never a parameter:

| Mode | Credential | Verifier | Row owner |
|---|---|---|---|
| `local` (standalone) | opaque token in `local_tokens` | `rhosocial.user`'s `AsyncLocalTokenVerifier` | the local `users.id`, as text |
| `agentplane` (console) | Keycloak JWT | `AsyncJwksCache` + `JwtTokenVerifier` (asymmetric only, `aud` exact, no request-path round trip) | the token's `sub` |

A standalone deployment also serves a **browser sign-in**: the library's
`LocalLoginSurface` is mounted on this process's own origin, with a host-only
signed session cookie. That cookie is a *page* credential, not a bearer token;
the two share only the account they resolve to.

| Transport | Token arrives as |
|---|---|
| Streamable HTTP | `Authorization: Bearer <token>` header |
| CLI (standalone only) | `--token`, `RHOSOCIAL_CONTACT_TOKEN`, or `RHOSOCIAL_CONTACT_TOKEN_FILE` |
| Browser pages (standalone only) | the signed session cookie, verified by `AsyncLocalSessionVerifier` |

The SDK's `AuthContextMiddleware` validates the header and publishes the result
on a request-scoped ContextVar; the CLI binds the same value explicitly. Both
are read by `identity.current_user_id()`, which is the only place identity is
obtained and which returns `str` either way.

The MCP HTTP surface is assembled by agentplane's `build_mcp_app`, so the PRM
document, the per-tool 403 and the request-body cap are not this project's code.
In `local` mode there is no authorization server, so PRM answers 404.

## Deployment Topology

contact-manager and schedule-manager are **independent services**, each with its
own schema (`RHOSOCIAL_CONTACT_DB_SCHEMA`, default `cm`). This service's own
tables carry the historical `cm_` prefix (`src/contact_manager/tables.py`); the
identity tables are the library's, under their own names, inside the same schema.
Consequences to keep in mind:

- **Within one deployment**, the account store is shared by whatever else points
  at that schema; across schemas, accounts are invisible to each other.
- A token issued for one deployment is rejected by another unless both share the
  same `local_tokens` rows and schema.
- Nothing in either service may JOIN or subquery into another schema's tables.
  The user filter is a property of *this* service's tables; it says nothing about
  rows another service owns.

## Dependencies

- `rhosocial-activerecord` — ORM (ActiveRecord pattern, Python)
- `rhosocial-activerecord-postgres` — PostgreSQL backend (psycopg3)
- `rhosocial-agentplane[mcp]` — identity kernel (JWKS verifier) and MCP assembly
  (`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM)
- `rhosocial-user[web]` — account store, password credentials, opaque local
  tokens and the mountable sign-in surface
- `rhosocial-webui` — the shared design system the sign-in page's styles come from
- `mcp[cli]` — Official MCP Python SDK v2
- `pypinyin` — pinyin transliteration, computed in Python and stored
