# Testing

## Framework

- `pytest` for test runner
- `pytest-asyncio` for async test support
- `pytest-cov` for coverage

## Running Tests

```bash
pytest tests/ -v
pytest tests/ -v --cov=contact_manager
```

## Test Files

| File | Needs a database | Covers |
|---|---|---|
| `test_offline.py` | no | identity context, generated SQL, DDL, validation, pinyin derivation |
| `test_identity.py` | no | identity-mode selection, credential-source selection, `sub`-keyed rows, text-column DDL |
| `test_scopes.py` | no | ASGI-level 401 / per-tool 403, PRM, manifest, probes, request-body cap |
| `test_live.py` | yes | accounts, credentials, CRUD, points, search, the isolation matrix |
| `test_cli.py` | yes | real subprocess: envelope, exit codes, cross-user refusal |

`test_scopes.py` asserts the application the deployment actually serves
(agentplane's `build_mcp_app` plus this service's anonymous endpoints), not a
private copy of the gate.  The one thing it cannot reach is tool *dispatch*:
below the gate sits the SDK's session manager, which needs a running lifespan, so
the allowed path is asserted over the composed gate with a recorder as its inner
app.  `test_identity.py` builds console identities explicitly rather than
rewriting the process environment, because the module-level assembly is built
once at import.

## Test Database

Connection settings come from the `.env` file at the project root (git-ignored).
Copy `.env.example` to `.env` and fill in your local values.
`conftest.db_config` **skips** the live suites when the host is unreachable, so
the two offline files still run anywhere.

A live database can be shared with `schedule-manager` — each application owns a
schema (`RHOSOCIAL_CONTACT_DB_SCHEMA`, default `cm`) — but the `tables` fixture
drops and recreates **only** this deployment's tables in that schema. If it ever
drops anything outside it, that is a bug, not a test-hygiene issue: it would
destroy another service's data.

The identity tests need no PostgreSQL at all: `conftest.offline_identity` builds
an in-memory SQLite database carrying `rhosocial.user`'s tables, and the composed
ASGI application is driven in-process. Only the address book's DDL is
PostgreSQL-specific.

## Test Patterns

- The `tables` fixture drops *before* creating, not only after. A table left
  over from an older schema survives `CREATE TABLE IF NOT EXISTS` and then breaks
  a `user_id` index.
- Use `db.create_pool()` with `db.request_scope()` (a server request) or
  `db.connection()` (a one-shot scope), never `Model.configure()` per class. Building a pool per test costs a full connect plus introspection every
  time.
- When a test needs to stub a classmethod, use `monkeypatch.setattr`. Assigning
  `Model.method = ...` outlives the test and silently disables real behaviour for
  everything that runs after it — which looks like a flaky failure in a
  completely unrelated class.
- Bind identity with the `as_user` fixture — `Contact.query()` raises
  `Unauthenticated` with no context, which is itself worth asserting.
- **Assert isolation through generated SQL where possible** (`to_sql()`), which
  needs no database and checks the contract directly rather than by observing
  results. Cover **both** owned tables; the point table is where a missed filter
  would be least obvious.
- Cross-user cases must assert both halves: that the call fails *and* that the
  target row is unchanged.
- Async tests use `pytest-asyncio` with `asyncio_mode = "auto"`
- Validation tests cover invalid/malicious input (SQL injection, XSS, boundary
  values, empty and whitespace-only names, out-of-vocabulary `kind`)
- CLI tests invoke the real subprocess and verify JSON output + exit codes.
  They are slow because every call pays the cold-start import cost.

## Cases this project adds that schedule-manager has no analogue for

A second owned table (`cm_contact_points`) creates a class of bug a single owned
table cannot produce, so the isolation matrix needs these on top of the usual
read/write cases:

- `add_contact_point(contact_id=<another user's contact>)` → `NOT_FOUND`, **and**
  assert that no row was created — including no orphan row carrying the caller's
  own `user_id` against someone else's `contact_id` (rule 9). Asserting only the
  error lets a half-broken version pass, because the orphan is invisible to both
  users.
- Soft-deleting a contact makes its points unreachable (rule 10). Check via
  `cm_contact_points` directly, not only through the contact tool, or the test
  passes for the wrong reason.
- Searching for a term that matches only another user's point returns nothing.
  A leak here would be a phone number in a search result, so it is the highest
  value case in the suite.
- Searching for a term that matches **no** point at all, so the first step
  returns an empty id list. Without a Python-side short-circuit this renders
  `IN ()` and raises a `QueryError`; the test is the regression lock on that
  branch. Search for something that exists in the *other* user's points — the
  empty-result path and the leak path are then the same query, which is the
  point.
- Duplicate names are legitimate: two contacts sharing a `name_normalized` both
  persist and both list. A constraint creeping in fails this test.
- Setting `is_primary` on a point clears it on the other points of the same
  `(contact_id, kind)` and leaves other kinds alone.
