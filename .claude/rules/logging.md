# Logging

## The ORM does not use the standard logging configuration

Setting `logging.getLogger("rhosocial").setLevel(...)` and attaching a
`logging.Filter` to the root logger — the two things one would reach for — both
do nothing at all here.  Each fails for its own reason, and both fail silently.

**1. The logger names are not under `rhosocial`.**  The per-model loggers are
named after the model class, so the output reads `[user:107]` and
`[ApiToken:203]`, not `rhosocial.activerecord...`.  `rhosocial` covers the
framework's own loggers and almost none of the noise.

**2. A filter on a `Logger` never sees propagated records.**  A `Filter` added to
a logger applies only to records emitted *through that logger*.  Records from
`rhosocial.activerecord...` reach the root handlers by propagation, and
propagation skips the ancestor loggers' filters.  So the filter never runs.

**3. The ORM attaches its own handlers and does not propagate.**
`LoggingConfig.get_logger` sets `propagate = False` and installs a
`StreamHandler` with its own formatter on each logger
(`logging/config.py:294-305`).  Those records never reach the root handlers at
all, so a root-level filter could not have filtered them even if it did run.

**4. Every model class has its own `LoggingConfig`.**
`LoggingMixin.__init_subclass__` assigns a fresh `LoggingConfig()` per subclass
(`logging/mixin.py:259-260`), each defaulting to `DEBUG`, and `get_logger` reads
the *class's* config rather than the global one.  Setting
`get_default_logging_config().default_level` therefore misses all of them.

What `config.configure_logging()` does instead, and why:

- pushes `default_level` down to each model class's own config object, obtained
  through `Model.get_logging_config()` (`models.MODELS` is the list);
- walks `logging.Logger.manager.loggerDict` and fixes up loggers that already
  exist, identified by their handler's formatter being an
  `ActiveRecordFormatter` — by formatter, not by name, because there is no common
  name prefix to match on;
- raises each handler's level as well, which drops records before the filter is
  consulted.

Setting `default_level` clears the config's `_configured_loggers` cache
(`logging/config.py:163-167`), so a logger already handed out is corrected the
next time it is asked for — which is why pushing the level down is enough even
for models configured before the call.

`loggerDict` also contains `PlaceHolder` objects — stand-ins for loggers that
exist only because a deeper name was configured.  They have no `handlers`, so
filter on `isinstance(entry, logging.Logger)`.

## What is left, and why it is acceptable

Four lines still appear on **stderr** at import time, before `configure_logging()`
can run:

```
DEBUG - [rhosocial.activerecord.backend.base.base:72] - Registered all standard type adapters.
INFO  - [rhosocial.activerecord.backend.base.base:56] - Initialized TypeAdaptionMixin ...
DEBUG - [rhosocial.activerecord.backend.impl.postgres.backend.base:49] - Registered PostgreSQL-specific ...
INFO  - [rhosocial.activerecord.backend.impl.postgres.backend.base:49] - AsyncPostgresBackend initialized
```

They are module-level log calls in the ORM, emitted while it is being imported.
Suppressing them would mean configuring logging before the import happens, which
conflicts with ordinary module-level imports.

This is acceptable because of where they go: **stderr, not stdout.**  The CLI
contract is a single JSON document on stdout, and that is intact.  A caller
parsing stdout never sees them; a human watching a terminal does.

## Startup cost

`python -c "import contact_manager.cli"` took 4.9 s, of which 2.8 s was
`identity.py` importing `mcp.server.auth.middleware.auth_context` — which drags
in the entire MCP SDK, client side included, for a function the CLI never calls.

`identity._sdk_access_token()` resolves it on first use and caches the result.
The MCP path pays the 2.8 s once per process; the CLI never pays it.  Startup
went from 4.9 s to 2.5 s.

The rest is genuine: `psycopg` (0.59 s) and `pypinyin` (0.38 s) are both needed
by a database-backed command.  This is why `test_cli.py` takes about four
minutes — one real subprocess per case, each paying a cold start.
