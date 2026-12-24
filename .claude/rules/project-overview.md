# Project Overview

## Purpose

An address book that exposes its functionality through:

1. **MCP tools over Streamable HTTP** — for LLM tool calling via the official
   `mcp` Python SDK, authenticated with a bearer token
2. **CLI commands** — same token, presented with `--token` / `CONTACT_TOKEN`

Both surfaces share one scoping mechanism (`UserScopedQuery`) and one credential
source per identity mode, so a token behaves identically on either surface.

## Core Concepts

- **Contact** — a person: name, company, title, department, birthday, note,
  favourite flag, tags. Soft-deleted via `deleted_at`, never hard-deleted.
- **ContactPoint** — one way to reach a contact: `(kind, value, label,
  is_primary)`. Several per contact. `kind` is a closed vocabulary: `mobile`,
  `phone`, `fax`, `email`, `im`, `website`, `address`, `other`. Hard-deleted,
  because a point is a child collection with no independent meaning — the same
  argument that puts `api_token_scopes` on `ON DELETE CASCADE`.
- **User** — account holder in a standalone deployment; `id` is a locally
  generated UUID (text), and `is_active` is its single "is it live" flag
- **ApiToken** — one bearer credential, invalidated by `revoked_at`; standalone
  mode only
- **ApiTokenScope** — one granted scope per row, composite primary key
- PostgreSQL with JSONB for `tags`; `TIMESTAMPTZ` throughout; `ILIKE` for search
- Scope vocabulary is closed: `contact.contacts:read`, `contact.contacts:write`.
  Only two, and deliberately not a third for points — a token that may edit a
  contact must be able to edit its phone numbers, and splitting that produces a
  state where a contact is editable but its details are not. The `contact.`
  prefix is the manifest's `app_id` (`contact_manager/manifest.py`), so the
  namespace the console grants is the one the tools are gated by.

## Identity

Every operation resolves a token to exactly one row-owner key before touching
data. The key is **text** in both deployment modes — the caller's opaque
identity, never an integer and never a parameter:

| Mode | Credential | Verifier | Row owner |
|---|---|---|---|
| `local` (standalone) | opaque token in `cm_api_tokens` | `ApiTokenCredentialSource` → `User.resolve_token` | the account's UUID |
| `agentplane` (console) | Keycloak JWT | `AsyncJwksCache` + `JwtTokenVerifier` (asymmetric only, `aud` exact, no request-path round trip) | the token's `sub` |

| Transport | Token arrives as |
|---|---|
| Streamable HTTP | `Authorization: Bearer <token>` header |
| CLI (standalone only) | `--token`, `CONTACT_TOKEN`, or `CONTACT_TOKEN_FILE` |

The SDK's `AuthContextMiddleware` validates the header and publishes the result
on a request-scoped ContextVar; the CLI binds the same value explicitly. Both
are read by `identity.current_user_id()`, which is the only place identity is
obtained and which returns `str` either way.

The MCP HTTP surface is assembled by agentplane's `build_mcp_app`, so the PRM
document, the per-tool 403 and the request-body cap are not this project's code.
In `local` mode there is no authorization server, so PRM answers 404.

## Deployment Topology

contact-manager and schedule-manager are **independent services** that may point
at the same database and the same schema. Every table carries the `cm_` prefix
(`src/contact_manager/tables.py`), so their `users` and `api_tokens` tables are
disjoint. Consequences to keep in mind:

- An account in one service is invisible to the other. Two accounts are opened,
  with two tokens.
- A token issued by one service is rejected by the other, because
  `User.resolve_token` only reads `cm_api_tokens`.
- Nothing in either service may JOIN or subquery into the other's tables. The
  user filter is a property of *this* service's tables; it says nothing about
  rows another service owns.

## Dependencies

- `rhosocial-activerecord` — ORM (ActiveRecord pattern, Python)
- `rhosocial-activerecord-postgres` — PostgreSQL backend (psycopg3)
- `rhosocial-agentplane[mcp]` — identity kernel (JWKS verifier) and MCP assembly
  (`auth_settings` / `build_mcp_app` / `ScopeEnforcement` / PRM)
- `mcp[cli]` — Official MCP Python SDK v2
- `pypinyin` — pinyin transliteration, computed in Python and stored
