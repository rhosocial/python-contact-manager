"""Runtime configuration, loaded from environment variables with .env fallback.

Four groups:

* database connection — ``CONTACT_DB_*``
* bearer token for local callers — ``CONTACT_TOKEN`` / ``CONTACT_TOKEN_FILE``
* remote server — ``CONTACT_BIND_*``, ``CONTACT_PUBLIC_URL``
* identity system — ``CONTACT_IDENTITY_*``

The identity selector is the strict one: ``CONTACT_IDENTITY_SYSTEM`` names
exactly one system, and supplying the coordinates of the other is an error
rather than something to ignore.  A process that holds both can be switched
per request by accident, and no request may choose its own identity system.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv
from rhosocial.activerecord.backend.errors import DatabaseError
from rhosocial.activerecord.backend.impl.postgres.config import PostgresConnectionConfig
from rhosocial.activerecord.logging.defaults import get_default_logging_config
from rhosocial.activerecord.logging.formatter import ActiveRecordFormatter

from .errors import ConfigurationError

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


def get_token() -> Optional[str]:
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
            raise DatabaseError(f"CONTACT_TOKEN_FILE points at a missing file: {resolved}")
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


def get_pool_config() -> "PoolConfigValues":
    _ensure_env_loaded()
    try:
        return PoolConfigValues(
            min_size=int(os.environ.get("CONTACT_POOL_MIN", "1")),
            max_size=int(os.environ.get("CONTACT_POOL_MAX", "10")),
        )
    except ValueError as e:
        raise DatabaseError(f"Invalid CONTACT_POOL_MIN/MAX: {e}") from e


def apply_cli_defaults() -> None:
    """Defaults a CLI process wants, applied before anything reads them.

    A CLI invocation is short-lived and uses one connection, so pool warmup
    would only cost an extra connect.  ``setdefault`` rather than assignment:
    an operator who set ``CONTACT_POOL_MIN`` keeps their value.
    """
    os.environ.setdefault("CONTACT_POOL_MIN", "0")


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
    what gets published as the resource identifier (see
    :class:`IdentityConfig`) and therefore what access tokens are bound to.
    """
    _ensure_env_loaded()
    return ServerConfig(
        bind_host=os.environ.get("CONTACT_BIND_HOST", "127.0.0.1"),
        bind_port=int(os.environ.get("CONTACT_BIND_PORT", "8000")),
        public_url=os.environ.get("CONTACT_PUBLIC_URL", "http://127.0.0.1:8000"),
        allowed_hosts=_split_list(os.environ.get("CONTACT_ALLOWED_HOSTS", "")),
        allowed_origins=_split_list(os.environ.get("CONTACT_ALLOWED_ORIGINS", "")),
    )


def get_worker_count() -> int:
    """Uvicorn worker processes. One worker is a single event loop on one core.

    ``CONTACT_WORKERS`` raises that ceiling; each worker opens its own pool, so
    the server needs ``workers * CONTACT_POOL_MAX`` connections in total.
    """
    _ensure_env_loaded()
    try:
        workers = int(os.environ.get("CONTACT_WORKERS", "1"))
    except ValueError:
        workers = 1
    return max(1, workers)


def get_uvicorn_log_level() -> str:
    """The uvicorn log level, ``CONTACT_UVICORN_LOG_LEVEL``.

    Separate from ``CONTACT_LOG_LEVEL``: this one is uvicorn's own setting, read
    before the process serves anything, and it has to be a level uvicorn knows
    rather than the name :func:`configure_logging` would resolve.
    """
    _ensure_env_loaded()
    return os.environ.get("CONTACT_UVICORN_LOG_LEVEL", "warning")


def get_deploy_environment(overrides: dict[str, str]) -> dict[str, str]:
    """This process's environment with the deployment's coordinates overlaid.

    A child process needs what this process inherited (``PATH``, locale, proxy
    settings) *and* the connection coordinates parsed from this service's own
    configuration, which the caller passes as ``overrides``.  Expanded here so
    an environment read stays in the one module that owns configuration.
    """
    _ensure_env_loaded()
    return {**os.environ, **overrides}


# ── Identity ─────────────────────────────────────────────────────────────────
#
# One codebase, two deployment modes.  The names below are the canonical
# ``<APP>_IDENTITY_*`` block every member of this family reads; only the prefix
# changes between applications, so an operator moving between them reads the
# same keys.

#: The mode selector and the coordinates of the ``agentplane`` mode.  Listed as
#: one tuple because a deployment may set none or all of them, never a subset.
IDENTITY_ENV_VARS = (
    "CONTACT_IDENTITY_SYSTEM",
    "CONTACT_IDENTITY_OAUTH_ISSUER",
    "CONTACT_IDENTITY_OAUTH_AUDIENCE",
    "CONTACT_IDENTITY_OAUTH_JWKS_URI",
    "CONTACT_IDENTITY_RESOURCE",
)

#: Keys that only exist for the ``agentplane`` mode.  Setting one of them under
#: ``local`` is a configuration error, not something to ignore: it describes a
#: console deployment whose tokens this process would not verify.
OAUTH_ENV_VARS = IDENTITY_ENV_VARS[1:]

#: Keycloak's JWKS lives at this fixed path below the realm; the issuer plus
#: this suffix is the default, so a console deployment normally names only the
#: issuer.
JWKS_PATH = "/protocol/openid-connect/certs"

#: The audience the shared authorization server binds tokens for this
#: application.  One per application; every service in the family has its own.
DEFAULT_IDENTITY_AUDIENCE = "contact"


class IdentitySystem(StrEnum):
    """The identity system a deployment selected for its whole lifetime.

    ``local``
        This service issues and checks its own opaque tokens (``cm_api_tokens``)
        and owns its users.  Nothing outside the process is consulted, which is
        what a single team running one instance wants.

    ``agentplane``
        A central OAuth 2.1 authorization server issues short-lived JWTs; every
        service verifies them locally against its JWKS.  There is no local
        account table on the request path — the row owner is the token's ``sub``.
    """

    LOCAL = "local"
    AGENTPLANE = "agentplane"

    @classmethod
    def parse(cls, value: str) -> "IdentitySystem":
        """Read the selector, refusing anything that is not a registered mode."""
        selected = (value or "").strip().lower()
        if not selected:
            raise ConfigurationError(
                "CONTACT_IDENTITY_SYSTEM must name one identity system; "
                f"choose one of: {cls.allowed()}"
            )
        try:
            return cls(selected)
        except ValueError as exc:
            raise ConfigurationError(
                f"CONTACT_IDENTITY_SYSTEM={value!r} is not a registered identity "
                f"system; choose one of: {cls.allowed()}"
            ) from exc

    @classmethod
    def allowed(cls) -> str:
        return ", ".join(member.value for member in cls)


@dataclass(frozen=True)
class IdentityConfig:
    """The selected identity system and only that system's coordinates.

    Constructed through :meth:`from_environment` in a deployment, or directly
    with explicit values (tests, an embedding process).  Validation lives here
    rather than in the caller so a half-configured console deployment fails at
    construction, which is the moment it is still cheap to fix.

    ``resource`` is the RFC 8707 identifier of the MCP endpoint — the URL a
    client dials, not the container's internal address.  ``agentplane`` requires
    it (``CONTACT_IDENTITY_RESOURCE`` or ``<public url>/mcp``); ``local`` derives
    it from ``CONTACT_PUBLIC_URL`` at assembly time, so ``None`` is the right
    value there.

    ``issuer`` is the authorization server for ``agentplane`` mode.  In
    ``local`` mode there is none: this service minted the token itself, so
    nothing is published to discover.
    """

    system: IdentitySystem = IdentitySystem.LOCAL
    issuer: Optional[str] = None
    audience: str = DEFAULT_IDENTITY_AUDIENCE
    jwks_uri: Optional[str] = None
    resource: Optional[str] = None

    def __post_init__(self) -> None:
        # Both URLs are published verbatim (the resource) or compared exactly
        # (the issuer), so a trailing slash is normalised once here rather than
        # at every use.  RFC 8414 §3.3 makes an issuer comparison exact, and
        # ``https://…/realms/rhosocial/`` is a different string from the value
        # the authorization server claims.
        if self.issuer is not None:
            object.__setattr__(self, "issuer", self.issuer.strip().rstrip("/"))
        if self.resource is not None:
            object.__setattr__(self, "resource", self.resource.strip().rstrip("/"))
        if self.system is IdentitySystem.AGENTPLANE:
            if not (self.issuer or "").strip():
                raise ConfigurationError(
                    "CONTACT_IDENTITY_OAUTH_ISSUER is required when "
                    "CONTACT_IDENTITY_SYSTEM=agentplane"
                )
            if self.jwks_uri is not None and not self.jwks_uri.strip():
                raise ConfigurationError(
                    "CONTACT_IDENTITY_OAUTH_JWKS_URI must not be blank when set"
                )
            if not (self.audience or "").strip():
                raise ConfigurationError(
                    "CONTACT_IDENTITY_OAUTH_AUDIENCE must not be blank when set"
                )
            if not (self.resource or "").strip():
                raise ConfigurationError(
                    "CONTACT_IDENTITY_RESOURCE (or CONTACT_PUBLIC_URL) is required "
                    "when CONTACT_IDENTITY_SYSTEM=agentplane"
                )
            return
        if self.issuer is not None or self.jwks_uri is not None:
            raise ConfigurationError(
                "CONTACT_IDENTITY_OAUTH_* is only used by the agentplane identity "
                "system; CONTACT_IDENTITY_SYSTEM=local checks its own token table "
                "instead — one deployment selects exactly one identity system"
            )
        if self.resource is not None:
            raise ConfigurationError(
                "CONTACT_IDENTITY_RESOURCE is only used by the agentplane identity "
                "system; a local deployment's resource is derived from "
                "CONTACT_PUBLIC_URL"
            )

    @property
    def is_console(self) -> bool:
        """Whether this deployment is a console (``agentplane``) member."""
        return self.system is IdentitySystem.AGENTPLANE

    def issuer_url(self, public_url: str) -> str:
        """The issuer slot handed to the SDK's ``AuthSettings``.

        Only its scheme-and-host half is used by the SDK, to build the
        ``resource_metadata`` URL in a 401 challenge.  ``local`` mode has no
        authorization server, so the deployment's own URL stands in — it is a
        real, reachable origin, which is what the challenge argument must be.
        """
        if self.issuer:
            return self.issuer
        return public_url.rstrip("/")

    def resource_url(self, public_url: str) -> str:
        """The RFC 8707 identifier of the MCP endpoint."""
        if self.resource:
            return self.resource.rstrip("/")
        return f"{public_url.rstrip('/')}/mcp"

    def jwks_endpoint(self) -> Optional[str]:
        """Where the issuer publishes its keys, or ``None`` in ``local`` mode."""
        if not self.is_console or not self.issuer:
            return None
        return self.jwks_uri or f"{self.issuer.rstrip('/')}{JWKS_PATH}"

    @classmethod
    def from_environment(cls) -> "IdentityConfig":
        """Read the canonical identity block, honouring the selector."""
        _ensure_env_loaded()
        system = IdentitySystem.parse(
            os.environ.get("CONTACT_IDENTITY_SYSTEM", IdentitySystem.LOCAL.value)
        )
        if system is IdentitySystem.LOCAL:
            supplied = [name for name in OAUTH_ENV_VARS if (os.environ.get(name) or "").strip()]
            if supplied:
                raise ConfigurationError(
                    f"CONTACT_IDENTITY_SYSTEM=local cannot be combined with "
                    f"{', '.join(supplied)}; one deployment selects exactly one "
                    f"identity system"
                )
            return cls(system=system, resource=None)

        # Read the server block only for the mode that needs a resource URL: a
        # standalone deployment's identity must not depend on bind settings.
        server = get_server_config()
        issuer = (os.environ.get("CONTACT_IDENTITY_OAUTH_ISSUER") or "").strip()
        audience = (os.environ.get("CONTACT_IDENTITY_OAUTH_AUDIENCE") or "").strip()
        jwks_uri = (os.environ.get("CONTACT_IDENTITY_OAUTH_JWKS_URI") or "").strip()
        resource = (os.environ.get("CONTACT_IDENTITY_RESOURCE") or "").strip()
        return cls(
            system=system,
            issuer=issuer,
            audience=audience or DEFAULT_IDENTITY_AUDIENCE,
            jwks_uri=jwks_uri or None,
            resource=resource or cls.mcp_resource_for(server),
        )

    @classmethod
    def mcp_resource_for(cls, server: ServerConfig) -> str:
        """``<public url>/mcp``: the default resource identifier."""
        return f"{server.public_url.rstrip('/')}/mcp"


def get_identity_config() -> IdentityConfig:
    """Read the identity block once per process."""
    return IdentityConfig.from_environment()
