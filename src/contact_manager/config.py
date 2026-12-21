"""Runtime configuration, loaded from environment variables with .env fallback.

Three groups:

* database connection — ``CONTACT_DB_*``
* bearer token for local callers — ``CONTACT_TOKEN`` / ``CONTACT_TOKEN_FILE``
* remote server — ``CONTACT_BIND_*``, ``CONTACT_PUBLIC_URL``
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from rhosocial.activerecord.backend.errors import DatabaseError
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.logging.defaults import get_default_logging_config
from rhosocial.activerecord.logging.formatter import ActiveRecordFormatter

DB_ENV_VARS = (
    "CONTACT_DB_HOST",
    "CONTACT_DB_PORT",
    "CONTACT_DB_NAME",
    "CONTACT_DB_USER",
    "CONTACT_DB_PASSWORD",
)

TOKEN_ENV_VARS = ("CONTACT_TOKEN", "CONTACT_TOKEN_FILE")

SERVER_ENV_VARS = (
    "CONTACT_BIND_HOST",
    "CONTACT_BIND_PORT",
    "CONTACT_PUBLIC_URL",
    "CONTACT_ALLOWED_HOSTS",
    "CONTACT_ALLOWED_ORIGINS",
)


@lru_cache(maxsize=1)
def _ensure_env_loaded() -> None:
    """Load ``.env`` once per process.

    ``lru_cache`` rather than a boolean and a ``global``: a flag is a
    rebindable module name, so setting it needs ``global`` and the answer to
    "has this run?" lives in a variable whose value depends on which code path
    assigned it last.  ``override=False`` throughout -- a variable already in
    the environment came from the operator, and a file on disk does not get to
    overrule that.
    """
    env_path = Path(__file__).resolve().parent.parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)


class _QuietOrm(logging.Filter):
    """Drop low-severity records from the ORM, whatever level it sets for itself."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self._level = level

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith("rhosocial"):
            return True
        return record.levelno >= self._level


def configure_logging() -> None:
    """Quiet the ORM down.

    Its default level is DEBUG and it logs every statement, which would bury the
    JSON envelope the CLI contract promises on stdout.  ``CONTACT_LOG_LEVEL``
    overrides.

    The ORM's logging is not configured the ordinary way, and every obvious
    approach silently does nothing:

    * ``logging.getLogger("rhosocial").setLevel(...)`` misses most of it.  The
      per-model loggers are named after the model class, not under ``rhosocial``,
      so they are not in that subtree.
    * A ``logging.Filter`` on the root logger sees nothing either.  A filter
      attached to a ``Logger`` only applies to records emitted through that
      logger, and these loggers are created with ``propagate = False`` and their
      own handlers (``logging/config.py:294-305``), so their records never reach
      the root handlers.
    * Setting the level on the *global* ``LoggingConfig`` is not enough either.
      ``LoggingMixin.__init_subclass__`` gives **every model class its own**
      ``LoggingConfig`` (``logging/mixin.py:259-260``), each defaulting to
      DEBUG, and ``get_logger`` reads the class's, not the global one.

    So the level is pushed down to each model class's own config object.
    ``LoggingConfig.__setattr__`` clears its ``_configured_loggers`` cache when
    ``default_level`` changes (``logging/config.py:163-167``), so a logger
    already handed out is corrected the next time it is asked for; the pass at
    the end covers the ones that already exist.
    """
    raw = os.environ.get("CONTACT_LOG_LEVEL", "WARNING").upper()
    level = getattr(logging, raw, None)
    if not isinstance(level, int):
        level = logging.WARNING

    logging.getLogger("rhosocial").setLevel(level)
    logging.getLogger("contact_manager").setLevel(level)

    for config in _orm_logging_configs():
        config.default_level = level

    marker = "contact_manager.orm_filter"
    for logger in _orm_loggers():
        logger.setLevel(level)
        for handler in logger.handlers:
            if handler.level == logging.NOTSET or handler.level > level:
                handler.setLevel(level)
            if any(getattr(f, "marker", None) == marker for f in handler.filters):
                continue
            quiet = _QuietOrm(level)
            quiet.marker = marker
            handler.addFilter(quiet)

    root = logging.getLogger()
    if not root.handlers:
        # Nothing installed: logging would fall back to ``lastResort``, which
        # writes to stderr at WARNING and cannot be filtered.  Install a handler
        # so application log records have somewhere to go.
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)


def _orm_logging_configs():
    """Every ``LoggingConfig`` the ORM is using, global and per-class."""
    yield get_default_logging_config()
    try:
        from .models import MODELS
    except Exception:  # pragma: no cover - models not importable yet
        return
    for model in MODELS:
        getter = getattr(model, "get_logging_config", None)
        if getter is None:
            continue
        try:
            config = getter()
        except Exception:  # pragma: no cover - defensive
            continue
        if config is not None:
            yield config


def _orm_loggers():
    """Loggers the ORM owns, recognised by its formatter rather than by name.

    Name matching does not work: the per-model loggers are named after the model
    class, so there is no common prefix to match on.  The formatter is the one
    thing they reliably share.
    """
    for entry in list(logging.Logger.manager.loggerDict.values()):
        # ``loggerDict`` also holds ``PlaceHolder`` objects — stand-ins for
        # loggers that exist only because a deeper name was configured.
        if not isinstance(entry, logging.Logger):
            continue
        if any(
            isinstance(handler.formatter, ActiveRecordFormatter)
            for handler in entry.handlers
        ):
            yield entry


def _require(names: tuple[str, ...], *, what: str) -> None:
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise DatabaseError(
            f"Missing {what}: "
            + ", ".join(missing)
            + ". Set them in the environment, or in the .env file next to the "
            "project root. When opencode injects them via mcp.environment, "
            "a {env:VAR} entry is only substituted when VAR is exported in "
            "the shell that launched opencode."
        )


def get_db_config() -> PostgresConnectionConfig:
    """Get database connection config from environment variables."""
    _ensure_env_loaded()
    _require(DB_ENV_VARS, what="database configuration")
    return PostgresConnectionConfig(
        host=os.environ["CONTACT_DB_HOST"],
        port=int(os.environ["CONTACT_DB_PORT"]),
        database=os.environ["CONTACT_DB_NAME"],
        username=os.environ["CONTACT_DB_USER"],
        password=os.environ["CONTACT_DB_PASSWORD"],
    )


# -- Identity system -------------------------------------------------------

#: Identity systems this deployment can select.  ``local`` is the bundled
#: self-contained system; ``agentplane`` is the Keycloak-backed one.
SUPPORTED_IDENTITY_SYSTEMS = ("local", "agentplane")

IDENTITY_DB_ENV_VARS = (
    "CONTACT_IDENTITY_DB_HOST",
    "CONTACT_IDENTITY_DB_PORT",
    "CONTACT_IDENTITY_DB_NAME",
    "CONTACT_IDENTITY_DB_USER",
    "CONTACT_IDENTITY_DB_PASSWORD",
)


def get_identity_system() -> str:
    """The identity system this deployment selected.

    Chosen once at deployment, never from a request header or a tool argument.
    ``local`` verifies the opaque access tokens of the bundled identity app;
    ``agentplane`` verifies Keycloak-issued JWTs.
    """
    _ensure_env_loaded()
    selected = (os.environ.get("CONTACT_IDENTITY_SYSTEM") or "local").strip()
    if selected not in SUPPORTED_IDENTITY_SYSTEMS:
        raise DatabaseError(
            f"CONTACT_IDENTITY_SYSTEM={selected!r} is not a registered identity "
            f"system; choose one of: {', '.join(SUPPORTED_IDENTITY_SYSTEMS)}"
        )
    return selected


def get_oauth_issuer() -> str:
    """The authorization server trusted in ``agentplane`` mode.

    Required there and ignored in ``local`` mode: a JWT verifier that does not
    know whose signatures it trusts accepts anyone's.
    """
    _ensure_env_loaded()
    issuer = (os.environ.get("CONTACT_OAUTH_ISSUER") or "").strip()
    if not issuer:
        raise DatabaseError(
            "CONTACT_OAUTH_ISSUER is required when "
            "CONTACT_IDENTITY_SYSTEM=agentplane"
        )
    return issuer


def get_oauth_jwks_uri() -> str:
    """The issuer's JWKS endpoint.

    Keycloak publishes it under ``protocol/openid-connect/certs``; the path is
    derived from the issuer when CONTACT_OAUTH_JWKS_URI is unset.
    """
    _ensure_env_loaded()
    configured = (os.environ.get("CONTACT_OAUTH_JWKS_URI") or "").strip()
    if configured:
        return configured
    issuer = get_oauth_issuer()
    if "/realms/" in issuer:
        return issuer.rstrip("/") + "/protocol/openid-connect/certs"
    return ""


def get_oauth_audience() -> tuple[str, ...]:
    """Accepted ``aud`` values in agentplane mode (comma separated)."""
    _ensure_env_loaded()
    raw = os.environ.get("CONTACT_OAUTH_AUDIENCE", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def get_identity_db_config() -> PostgresConnectionConfig:
    """Where the identity system keeps its tables.

    ``CONTACT_IDENTITY_CONNECTION`` is a named-connection FQN; otherwise the
    ``CONTACT_IDENTITY_DB_*`` block is used.  With neither, the identity
    tables are assumed to live in the contact database, so its connection is
    reused.
    """
    _ensure_env_loaded()
    configured = os.environ.get("CONTACT_IDENTITY_CONNECTION")
    if configured:
        from rhosocial.activerecord.backend.named_connection import (
            NamedConnectionResolver,
        )

        return NamedConnectionResolver(configured).load().resolve({})
    if os.environ.get("CONTACT_IDENTITY_DB_HOST"):
        _require(IDENTITY_DB_ENV_VARS, what="identity database configuration")
        return PostgresConnectionConfig(
            host=os.environ["CONTACT_IDENTITY_DB_HOST"],
            port=int(os.environ["CONTACT_IDENTITY_DB_PORT"]),
            database=os.environ["CONTACT_IDENTITY_DB_NAME"],
            username=os.environ["CONTACT_IDENTITY_DB_USER"],
            password=os.environ["CONTACT_IDENTITY_DB_PASSWORD"],
        )
    return get_db_config()


def get_token() -> str | None:
    """Return the bearer token for a local caller, or ``None`` if none is set.

    ``CONTACT_TOKEN_FILE`` is preferred over ``CONTACT_TOKEN`` when both are
    present: the file can be chmod 600, whereas a value exported into the
    environment is visible in ``/proc/<pid>/environ`` and to anything that can
    read the shell.  Neither should ever be committed — put the token in the
    client's own config, and have opencode substitute ``{env:VAR}``.
    """
    _ensure_env_loaded()
    path = os.environ.get("CONTACT_TOKEN_FILE")
    if path:
        resolved = Path(path).expanduser()
        if not resolved.exists():
            raise DatabaseError(
                f"CONTACT_TOKEN_FILE points at a missing file: {resolved}"
            )
        token = resolved.read_text(encoding="utf-8").strip()
        if not token:
            raise DatabaseError(f"CONTACT_TOKEN_FILE is empty: {resolved}")
        return token
    token = (os.environ.get("CONTACT_TOKEN") or "").strip()
    return token or None


@dataclass(frozen=True)
class PoolConfigValues:
    """Connection pool sizing.

    ``min_size`` is the warmup count: 0 skips the warmup connections entirely,
    which is what a short-lived CLI process wants.  A long-running server should
    keep a small positive value so the first requests do not pay for a connect.
    """

    min_size: int = 1
    max_size: int = 10
    #: Note: with ``CONTACT_WORKERS > 1`` every worker opens its own pool, so
    #: the server needs ``workers * max_size`` connections in total.


def get_pool_config() -> PoolConfigValues:
    _ensure_env_loaded()
    try:
        return PoolConfigValues(
            min_size=int(os.environ.get("CONTACT_POOL_MIN", "1")),
            max_size=int(os.environ.get("CONTACT_POOL_MAX", "10")),
        )
    except ValueError as e:
        raise DatabaseError(f"Invalid CONTACT_POOL_MIN/MAX: {e}") from e


@dataclass(frozen=True)
class ServerConfig:
    """Everything needed to expose the MCP server over Streamable HTTP."""

    bind_host: str = "127.0.0.1"
    bind_port: int = 8000
    public_url: str = "http://127.0.0.1:8000"
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()

    @property
    def mcp_path(self) -> str:
        return f"{self.public_url.rstrip('/')}/mcp"

    @property
    def hostname(self) -> str:
        """Host component of :attr:`public_url`, without the port."""
        return urlsplit(self.public_url).hostname or "127.0.0.1"

    @property
    def scheme(self) -> str:
        return urlsplit(self.public_url).scheme or "http"

    @property
    def is_loopback(self) -> bool:
        return self.hostname in {"127.0.0.1", "localhost", "::1"}

    def effective_allowed_hosts(self) -> list[str]:
        """Host allowlist for DNS-rebinding protection.

        The SDK matches entries exactly, except for a trailing ``:*`` which means
        "any port" (``server/transport_security.py:50-68``).  A bare ``*`` is
        *not* a wildcard — it only matches the literal string, so using one as a
        default would reject every request including the server's own.
        """
        if self.allowed_hosts:
            return list(self.allowed_hosts)
        return [f"{self.hostname}:*", "localhost:*", "127.0.0.1:*"]

    def effective_allowed_origins(self) -> list[str]:
        """Origin allowlist; an absent Origin header is allowed regardless."""
        if self.allowed_origins:
            return list(self.allowed_origins)
        return [f"{self.scheme}://{self.hostname}:*"]


def _split_list(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def get_server_config() -> ServerConfig:
    """Read the remote-server settings, falling back to loopback defaults.

    Nothing here is required to import the package; ``run_server`` is what needs
    them.  ``CONTACT_PUBLIC_URL`` must be the externally reachable URL — it is
    what gets published as the resource identifier and therefore what access
    tokens are bound to.
    """
    _ensure_env_loaded()
    return ServerConfig(
        bind_host=os.environ.get("CONTACT_BIND_HOST", "127.0.0.1"),
        bind_port=int(os.environ.get("CONTACT_BIND_PORT", "8000")),
        public_url=os.environ.get("CONTACT_PUBLIC_URL", "http://127.0.0.1:8000"),
        allowed_hosts=_split_list(os.environ.get("CONTACT_ALLOWED_HOSTS", "")),
        allowed_origins=_split_list(os.environ.get("CONTACT_ALLOWED_ORIGINS", "")),
    )
